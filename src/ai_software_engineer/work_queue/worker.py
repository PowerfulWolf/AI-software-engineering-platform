"""Single-Worker supervision of existing bounded orchestration steps."""

from __future__ import annotations

import fcntl
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock, Thread
from typing import TYPE_CHECKING

from pymysql.cursors import DictCursor

from ai_software_engineer.agents.continuation import ContinuationExecutionUncertain
from ai_software_engineer.agents.execution import ExecutionAbortReason, bind_execution_guard
from ai_software_engineer.artifacts import ArtifactStore
from ai_software_engineer.artifacts.ordering import ArtifactOrderingError
from ai_software_engineer.artifacts.ports import ArtifactRef
from ai_software_engineer.domain import Artifact, WorkItemStatus
from ai_software_engineer.domain.continuation import task_intent_sha256
from ai_software_engineer.domain.delivery_disposition import (
    DeliveryDisposition,
    DeliveryFailureFacts,
    DeliveryNextAction,
    DeliveryResponsibility,
    decide_delivery_disposition,
)
from ai_software_engineer.domain.native_verification import (
    NativeVerificationWaiting,
    NativeVerificationWaitReason,
)
from ai_software_engineer.domain.task import Task
from ai_software_engineer.execution import CommandExecutionUncertain
from ai_software_engineer.knowledge.assessment_rejection import KnowledgeAssessmentRejected
from ai_software_engineer.knowledge.gaps import (
    KnowledgeGap,
    KnowledgeGapRaised,
    KnowledgeGapRouting,
    KnowledgeResolution,
)
from ai_software_engineer.knowledge.models import KnowledgeError, KnowledgeRunBinding, digest
from ai_software_engineer.knowledge.queue import QueueKnowledgeWaitPort
from ai_software_engineer.knowledge.store import KnowledgeRecordStore
from ai_software_engineer.orchestration import RetryResult
from ai_software_engineer.orchestration.steps import BoundedRunControl, RoleRunBoundary
from ai_software_engineer.owned_processes import OwnedProcessesUncertain
from ai_software_engineer.recovery.preparation_progress import record_execution_claimed
from ai_software_engineer.redaction import redact_text
from ai_software_engineer.runtime import RuntimeRunResult, RuntimeSession
from ai_software_engineer.service_pause import (
    ServicePauseRequested,
    pause_admission,
    service_pause_requested,
)
from ai_software_engineer.store import MySqlTaskRepository
from ai_software_engineer.work_queue.dispatcher import DispatcherLoop, DispatcherTickStatus
from ai_software_engineer.work_queue.execution_store import (
    MySqlRoleQueue,
    QueuedRoleStep,
    RoleQueueAdmission,
)
from ai_software_engineer.work_queue.models import QueueArtifactReceipt, QueueClaim
from ai_software_engineer.work_queue.ports import (
    DeliveryQueuePending,
    QueueConflict,
    QueueCorruption,
    QueueLeaseLost,
)

if TYPE_CHECKING:
    from ai_software_engineer.learning_auto_collection import AutomaticLearningCollector
    from ai_software_engineer.learning_work_items import LearningWorkItemRegistrar


class WorkerLease:
    def __init__(self, queue: MySqlRoleQueue, claim: QueueClaim, owner_token: str) -> None:
        self.queue, self.claim = queue, claim
        self._token = owner_token
        self._stop = Event()
        self._lost = Event()
        self._abort_reason: ExecutionAbortReason | None = None
        self._lifecycle = Lock()
        self._knowledge_wait: KnowledgeGap | None = None
        self._delivery_wait: DeliveryDisposition | None = None
        self._ttl = claim.lease.expires_at - claim.lease.acquired_at
        self._expires_at = claim.lease.expires_at
        self._thread = Thread(target=self._heartbeat, name="delivery-role-heartbeat", daemon=True)

    def start(self) -> None:
        self.queue.start(
            self.claim.work_item.id,
            lease_id=self.claim.lease.id,
            owner_token=self._token,
            now=datetime.now(UTC),
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(35)
        if self._thread.is_alive():
            if self._abort_reason is None:
                self._abort_reason = ExecutionAbortReason(detail="heartbeat_stop_timeout")
            self._lost.set()
            raise QueueLeaseLost(
                "Worker heartbeat did not stop", execution_abort_reason=self._abort_reason
            )

    def _heartbeat(self) -> None:
        while not self._stop.wait(min(10, self._ttl.total_seconds() / 3)):
            with self._lifecycle:
                if self._stop.is_set():
                    return
                try:
                    now = datetime.now(UTC)
                    self.queue.renew(
                        self.claim.work_item.id,
                        lease_id=self.claim.lease.id,
                        owner_token=self._token,
                        now=now,
                        expires_at=now + self._ttl,
                    )
                    self._expires_at = now + self._ttl
                except Exception:
                    if self._abort_reason is None:
                        self._abort_reason = ExecutionAbortReason(detail="renewal_exception")
                    self._lost.set()
                    return

    def check(self) -> None:
        if self._delivery_wait is not None:
            raise DeliveryWaiting(self._delivery_wait)
        if self._knowledge_wait is not None:
            raise KnowledgeGapRaised(self._knowledge_wait)
        if not self._lost.is_set() and datetime.now(UTC) >= self._expires_at:
            self._abort_reason = ExecutionAbortReason(detail="local_expiry")
            self._lost.set()
        if self._lost.is_set():
            raise QueueLeaseLost(
                "Worker lease renewal was lost", execution_abort_reason=self._abort_reason
            )

    def mutation_fence(self, cursor: DictCursor, task_id: str) -> None:
        self.check()
        if task_id != self.claim.work_item.task_id:
            raise QueueConflict("Worker cannot mutate another Task")
        self.queue.assert_owner(cursor, self.claim, self._token, now=datetime.now(UTC))

    @contextmanager
    def write_scope(self) -> Iterator[None]:
        self.check()
        with self.queue.fence(self.claim, self._token):
            yield

    def accept(self, store: ArtifactStore, artifact: Artifact) -> ArtifactRef:
        self.check()
        return self.queue.accept_artifact(self.claim, self._token, store, artifact)

    def finish(self, next_step: QueuedRoleStep | None, now: datetime) -> None:
        with self._lifecycle:
            self.check()
            self.queue.finish(
                self.claim, self._token, next_step=next_step, now=now, guard=self.check
            )
            self._stop.set()

    def wait_for_delivery(self, disposition: DeliveryDisposition) -> None:
        with self._lifecycle:
            self.check()
            if disposition.action is DeliveryNextAction.TERMINATE:
                raise QueueConflict("termination is not a recoverable queue wait")
            self.queue.wait(
                self.claim.work_item.id,
                lease_id=self.claim.lease.id,
                owner_token=self._token,
                status=WorkItemStatus.WAITING_HUMAN
                if disposition.responsibility is DeliveryResponsibility.PRODUCT
                else WorkItemStatus.WAITING_DEPENDENCY,
                reason=disposition.reason,
                now=datetime.now(UTC),
                disposition=disposition,
            )
            self._delivery_wait = disposition
            self._stop.set()

    def wait_for_knowledge(
        self,
        binding: KnowledgeRunBinding,
        routing: KnowledgeGapRouting,
        records: KnowledgeRecordStore,
    ) -> None:
        with self._lifecycle:
            self.check()
            gap = records.get("gaps", routing.gap_id, KnowledgeGap)
            QueueKnowledgeWaitPort(
                self.queue,
                claim=self.claim,
                owner_token=self._token,
                binding=binding,
                records=records,
                clock=lambda: datetime.now(UTC),
            ).wait(binding, routing)
            # Publish the local boundary only after the owner-fenced wait commits.
            # A heartbeat must never renew the now released claim, nor may this
            # Worker use its old execution authority after returning from wait.
            self._knowledge_wait = gap
            self._stop.set()


class DeliveryWaiting(DeliveryQueuePending):
    """A committed queue wait, never a terminal Task or a role verdict."""

    def __init__(self, disposition: DeliveryDisposition) -> None:
        self.disposition = disposition
        super().__init__(disposition.reason)


class WorkerDeliveryFailureControl:
    """Compose the shared decision with the current, real owner-fenced claim."""

    def __init__(self, guard: WorkerExecutionGuard) -> None:
        self.guard = guard

    def wait(
        self,
        task: Task,
        *,
        classification: str,
        reason: str,
        source_revision: str,
        artifact_ids: tuple[str, ...],
    ) -> None:
        self.guard.check()
        lease = self.guard.lease
        if lease is None:
            raise QueueConflict("delivery wait requires a real claim")
        item = lease.claim.work_item
        if item.task_id != task.id:
            raise QueueConflict("delivery wait Task does not match the claimed WorkItem")
        facts = DeliveryFailureFacts.model_validate(
            {
                "task_id": task.id,
                "work_item_id": item.id,
                "role": item.role,
                "classification": classification,
                "source_revision": source_revision,
                "task_intent_sha256": task_intent_sha256(task),
                "checkpoint_sequence": item.checkpoint_sequence,
                "budget_available": (
                    task.attempts < task.max_attempts
                    and (
                        (
                            task.retry_policy is None
                            or task.transient_failures(item.role)
                            < task.retry_policy.transient_limit(item.role)
                        )
                        if classification == "TRANSIENT_INFRA"
                        # Unknown/permanent execution failures consume ordinary
                        # work, even when their provider code allows outages.
                        else not task.work_budget_exhausted
                    )
                ),
                "retry_authorized": False,
                "evidence_ids": artifact_ids,
            }
        )
        disposition = decide_delivery_disposition(facts).model_copy(
            update={"detail": redact_text(reason).text}
        )
        if disposition.action is DeliveryNextAction.TERMINATE:
            return
        # Preserve safe detailed evidence separately from the controlled summary.
        # A model's text can explain facts but cannot choose their responsibility.
        lease.wait_for_delivery(disposition)
        raise DeliveryWaiting(disposition)


class WorkerExecutionGuard:
    """Mutable binding owned by the supervisor, never exposed as an Agent tool."""

    def __init__(self) -> None:
        self.lease: WorkerLease | None = None
        self.inherited_fds: tuple[int, ...] = ()
        self._task_scope_binding: tuple[str, int, Path, int, int] | None = None

    def check_task_scope(self, task_id: str) -> None:
        """Check a real owned process lock without granting Worker execution authority."""
        binding = self._task_scope_binding
        if binding is None or binding[0] != task_id or self.inherited_fds != (binding[1],):
            raise QueueConflict("engineering action requires the exact held Task process lock")
        _, fd, path, device, inode = binding
        try:
            opened, visible = os.fstat(fd), path.lstat()
            if (
                any(parent.is_symlink() for parent in path.parents)
                or (opened.st_dev, opened.st_ino) != (device, inode)
                or (visible.st_dev, visible.st_ino) != (device, inode)
                or not stat.S_ISREG(opened.st_mode)
                or not stat.S_ISREG(visible.st_mode)
                or opened.st_uid != os.getuid()
                or opened.st_nlink != 1
                or stat.S_IMODE(opened.st_mode) & 0o077
            ):
                raise QueueConflict("Task process lock descriptor or ownership changed")
            probe = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
            try:
                probed = os.fstat(probe)
                if (probed.st_dev, probed.st_ino) != (device, inode):
                    raise QueueConflict("Task process lock changed during ownership observation")
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    fcntl.flock(probe, fcntl.LOCK_UN)
                    raise QueueConflict("Task process lock is no longer held")
            finally:
                os.close(probe)
        except OSError as error:
            raise QueueConflict("Task process lock descriptor is no longer live") from error

    def check(self) -> None:
        if self.lease is None:
            raise QueueConflict("delivery execution requires an active Worker")
        self.lease.check()

    @contextmanager
    def write_scope(self) -> Iterator[None]:
        self.check()
        assert self.lease is not None
        with self.lease.write_scope():
            yield

    @contextmanager
    def task_scope(self, root: Path, task_id: str) -> Iterator[None]:
        if self._task_scope_binding is not None:
            raise QueueConflict("Task process lock scope cannot be nested")
        if any(path.is_symlink() for path in (root, *root.parents)):
            raise QueueConflict("Worker lock root contains a symlink")
        root.mkdir(parents=True, exist_ok=True)
        # TaskId has already passed Task validation; hash it to keep this seam independent.
        import hashlib

        name = hashlib.sha256(task_id.encode()).hexdigest() + ".lock"
        fd = os.open(root / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        identity = os.fstat(fd)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise DeliveryQueuePending("Task still has a live execution process") from error
            self.inherited_fds = (fd,)
            self._task_scope_binding = (task_id, fd, root / name, identity.st_dev, identity.st_ino)
            self.check_task_scope(task_id)
            yield
        finally:
            self.inherited_fds = ()
            self._task_scope_binding = None
            try:
                current = os.fstat(fd)
                if (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino):
                    os.close(fd)
            except OSError:
                pass


class AcceptedArtifactStore:
    """Exclude unaccepted filesystem remnants from ordinary orchestrator recovery."""

    def __init__(
        self,
        delegate: ArtifactStore,
        queue: MySqlRoleQueue,
        task_id: str,
        guard: WorkerExecutionGuard,
        *,
        learning_registrar: LearningWorkItemRegistrar | None = None,
        learning_collector: AutomaticLearningCollector | None = None,
    ) -> None:
        self.delegate, self.queue, self.task_id, self.guard = delegate, queue, task_id, guard
        # Optional post-acceptance hook; None keeps acceptance exactly unchanged.
        self.learning_registrar = learning_registrar
        self.learning_collector = learning_collector

    def put(self, artifact: Artifact) -> ArtifactRef:
        if self.queue.admission(self.task_id) is None:
            # Only the deterministic approved-plan bootstrap runs before adoption.
            from ai_software_engineer.domain import AgentRole

            if artifact.producer.role is not AgentRole.ORCHESTRATOR:
                raise QueueConflict("unadopted Task cannot publish a delivery Artifact")
            return self.delegate.put(artifact)
        self.guard.check()
        assert self.guard.lease is not None
        ref = self.guard.lease.accept(self.delegate, artifact)
        # The owner-fenced publication is committed and the return value is fixed.
        # Learning registration is isolated: it never changes the acceptance
        # result, its exception semantics, Task state or any verdict.
        registrar = self.learning_registrar
        if registrar is not None:
            with suppress(Exception):
                registrar.register_accepted(artifact, ref, artifact.producer.run_id)
        # L7: one bounded automatic Learning batch after registration, isolated the
        # same way; the returned ref and exception semantics stay unchanged.
        collector = self.learning_collector
        if collector is not None:
            with suppress(Exception):
                collector.trigger()
        return ref

    def _accepted(self) -> dict[str, str] | None:
        admission = self.queue.admission(self.task_id)
        if admission is None:
            return None
        receipts = (
            *admission.legacy_artifacts,
            *(record.receipt for record in self.queue.accepted(self.task_id)),
        )
        rejected = self.queue.rejected_output_artifact_ids(self.task_id)
        rejected = rejected | (
            self.queue.rejected_static_qa_artifact_ids(self.task_id)
            if hasattr(self.queue, "rejected_static_qa_artifact_ids")
            else frozenset()
        )
        # A publication receipt may precede the final semantic checkpoint gate.
        # Only the exact consumed rejection decision excludes that publication;
        # its legal supersedes ancestors and immutable bytes remain available.
        return {
            item.artifact_id: item.sha256 for item in receipts if item.artifact_id not in rejected
        }

    def get(self, artifact_id: str) -> Artifact:
        artifact = self.delegate.get(artifact_id)
        accepted = self._accepted()
        if artifact.task_id != self.task_id or (
            accepted is not None and accepted.get(artifact_id) != artifact.integrity.sha256
        ):
            raise QueueCorruption("Artifact has no matching accepted receipt")
        return artifact

    def list_for_task(self, task_id: str) -> tuple[Artifact, ...]:
        if task_id != self.task_id:
            raise QueueConflict("Worker Artifact store is Task-bound")
        accepted = self._accepted()
        if accepted is None:
            return self.delegate.list_for_task(task_id)
        return tuple(self.get(identity) for identity in sorted(accepted))


class WorkerKnowledgeWait:
    def __init__(self, guard: WorkerExecutionGuard, records: KnowledgeRecordStore) -> None:
        self.guard, self.records = guard, records

    def wait(self, binding: KnowledgeRunBinding, routing: KnowledgeGapRouting) -> None:
        self.guard.check()
        assert self.guard.lease is not None
        self.guard.lease.wait_for_knowledge(binding, routing, self.records)


StepBuilder = Callable[[RoleRunBoundary, str | None, datetime], QueuedRoleStep]
DispatcherFactory = Callable[[QueuedRoleStep], DispatcherLoop]


class QueuedDeliverySupervisor:
    """Compatibility Manager calls supervise real, separately claimed role steps."""

    def __init__(
        self,
        *,
        queue: MySqlRoleQueue,
        guard: WorkerExecutionGuard,
        artifacts: AcceptedArtifactStore,
        allocation_sha256: str,
        repository_id: str,
        records: KnowledgeRecordStore,
        locks_root: Path,
        build_step: StepBuilder,
        dispatcher: DispatcherFactory,
        preparation_guard: Callable[[Task, QueuedRoleStep, QueueClaim], None] | None = None,
    ) -> None:
        self.queue, self.guard, self.artifacts = queue, guard, artifacts
        self.allocation_sha256, self.repository_id = allocation_sha256, repository_id
        self.records, self.locks_root = records, locks_root
        self.build_step, self.dispatcher = build_step, dispatcher
        self.preparation_guard = preparation_guard

    def run(
        self,
        runtime: RuntimeSession,
        task_id: str,
        *,
        terminal_result: Callable[[], RetryResult | None],
        close_worktrees: Callable[[], None],
    ) -> RetryResult:
        with self.guard.task_scope(self.locks_root, task_id):
            result = self._run(runtime, task_id, terminal_result=terminal_result)
            # An interrupted/waiting Run keeps even its clean worktree: removing
            # it leaves its immutable branch behind and prevents exact reopening.
            # Dirty worktrees also remain subject to native recovery approval.
            close_worktrees()
            return result

    def _run(
        self,
        runtime: RuntimeSession,
        task_id: str,
        *,
        terminal_result: Callable[[], RetryResult | None],
    ) -> RetryResult:
        repository = runtime.task_repository
        if not isinstance(repository, MySqlTaskRepository):
            raise ValueError("production Worker requires MySQL Task mutation fencing")
        if service_pause_requested():
            raise DeliveryQueuePending("服务重启已暂停角色领取, 当前阶段和队列保留。")
        admission = self.queue.admission(task_id)
        if admission is None:
            existing = terminal_result()
            if existing is not None:
                return existing
            first = runtime.run_step(task_id, BoundedRunControl(repository))
            if not isinstance(first, RoleRunBoundary):
                return first.result
            step = self.build_step(first, None, datetime.now(UTC))
            admission = RoleQueueAdmission(
                task_id=task_id,
                repository_id=self.repository_id,
                allocation_sha256=self.allocation_sha256,
                legacy_artifacts=tuple(
                    QueueArtifactReceipt(artifact_id=a.artifact_id, sha256=a.integrity.sha256)
                    for a in self.artifacts.delegate.list_for_task(task_id)
                ),
            )
            self.queue.admit(admission, step)
        if (
            admission.allocation_sha256 != self.allocation_sha256
            or admission.repository_id != self.repository_id
        ):
            raise QueueConflict("queued delivery allocation changed")
        # A finite Task attempt budget bounds successful role invocations. Lease
        # recovery may wait briefly, but capacity shortage never spins forever.
        for _ in range(max(64, repository.get(task_id).max_attempts * 4 + 8)):
            if service_pause_requested():
                raise DeliveryQueuePending("服务重启已暂停后续角色领取, 当前交付阶段和队列保留。")
            pending = tuple(
                item
                for item in self.queue.items_for_task(task_id)
                if item.status is not WorkItemStatus.CLOSED
            )
            if not pending:
                existing = terminal_result()
                if existing is None:
                    raise QueueCorruption("nonterminal adopted Task has no queued step")
                return existing
            if len(pending) != 1:
                raise QueueCorruption("serial Task has multiple open role steps")
            item = pending[0]
            step = self.queue.step(item.id)
            if item.status in {WorkItemStatus.WAITING_HUMAN, WorkItemStatus.WAITING_DEPENDENCY}:
                if item.wait_disposition is not None:
                    raise DeliveryWaiting(item.wait_disposition)
                self._resume_knowledge(item.id, item.wait_reason or "")
            try:
                with pause_admission():
                    tick = self.dispatcher(step).tick(now=datetime.now(UTC), work_item_id=item.id)
            except ServicePauseRequested as error:
                raise DeliveryQueuePending("服务重启已暂停后续角色领取, 队列保留。") from error
            if tick.status is not DispatcherTickStatus.DISPATCHED:
                raise DeliveryQueuePending(
                    "Role is queued or its previous execution lease has not expired"
                )
            assert tick.claim is not None and tick.lease_owner_token is not None
            record_execution_claimed(tick.claim, step.boundary, self.allocation_sha256)
            lease = WorkerLease(self.queue, tick.claim, tick.lease_owner_token)
            lease.start()
            self.guard.lease = lease
            repository.mutation_fence = lease.mutation_fence
            try:
                existing = terminal_result()
                with bind_execution_guard(self.guard):
                    if existing is None and self.preparation_guard is not None:
                        self.preparation_guard(repository.get(task_id), step, tick.claim)
                    outcome = (
                        existing
                        if existing is not None
                        else runtime.run_step(
                            task_id,
                            BoundedRunControl(repository, permit=step.boundary, guard=lease.check),
                        )
                    )
                now = datetime.now(UTC)
                next_step = (
                    self.build_step(outcome, item.id, now)
                    if isinstance(outcome, RoleRunBoundary)
                    else None
                )
                lease.finish(next_step, now)
                if next_step is None:
                    if isinstance(outcome, RoleRunBoundary):
                        raise QueueCorruption("terminal outcome is still a boundary")
                    return outcome.result if isinstance(outcome, RuntimeRunResult) else outcome
            except ServicePauseRequested as error:
                WorkerDeliveryFailureControl(self.guard).wait(
                    repository.get(task_id),
                    classification="SERVICE_PAUSED",
                    reason="本次执行因服务重启受控暂停。停止事实与工作现场保留, 等待工程核验接续。",
                    source_revision=step.boundary.source_revision,
                    artifact_ids=error.evidence_ids,
                )
                raise
            except ArtifactOrderingError:
                WorkerDeliveryFailureControl(self.guard).wait(
                    repository.get(task_id),
                    classification="PLATFORM_BUG",
                    reason="已接纳的历史产物无法确定当前顺序。原任务和现场已保留。"
                    "请工程负责人核验封存记录与父链。不能按模型时间或随机编号选择产物。",
                    source_revision=step.boundary.source_revision,
                    artifact_ids=(),
                )
                raise
            except KnowledgeAssessmentRejected as error:
                observation = error.observation
                WorkerDeliveryFailureControl(self.guard).wait(
                    repository.get(task_id),
                    classification="INVALID_OUTPUT" if observation is not None else "PLATFORM_BUG",
                    reason=error.safe_message,
                    source_revision=step.boundary.source_revision,
                    artifact_ids=(
                        "knowledge-assessment-rejection://" + observation.observation_sha256,
                    )
                    if observation
                    else (),
                )
                raise
            except KnowledgeGapRaised:
                # A real knowledge gap already owns its committed queue wait.
                raise
            except KnowledgeError as error:
                from ai_software_engineer.knowledge.diagnostics import knowledge_error_code

                WorkerDeliveryFailureControl(self.guard).wait(
                    repository.get(task_id),
                    classification="PLATFORM_BUG",
                    reason="知识准备记录无法通过平台校验, 原执行和现场保留: "
                    + knowledge_error_code(error),
                    source_revision=step.boundary.source_revision,
                    artifact_ids=(),
                )
                raise
            except (
                ContinuationExecutionUncertain,
                CommandExecutionUncertain,
                OwnedProcessesUncertain,
            ) as uncertain:
                _log_uncertain_chain(task_id, uncertain)
                WorkerDeliveryFailureControl(self.guard).wait(
                    repository.get(task_id),
                    classification="EXECUTION_UNCERTAIN",
                    reason="执行调用或受控命令是否已结束无法确认。原任务和现场已保留，等待工程核验。",  # noqa: RUF001
                    source_revision=step.boundary.source_revision,
                    artifact_ids=(),
                )
                raise
            except NativeVerificationWaiting as error:
                WorkerDeliveryFailureControl(self.guard).wait(
                    repository.get(task_id),
                    classification=(
                        "EXECUTION_UNCERTAIN"
                        if error.reason is NativeVerificationWaitReason.EXECUTION_UNCERTAIN
                        else "ENVIRONMENT_UNAVAILABLE"
                    ),
                    reason=str(error),
                    source_revision=step.boundary.source_revision,
                    artifact_ids=(
                        ("native-verification://" + error.record_sha256,)
                        if error.record_sha256 is not None
                        else ()
                    ),
                )
                raise
            finally:
                repository.mutation_fence = None
                self.guard.lease = None
                lease.stop()
        raise QueueCorruption("Worker exceeded serial Task scheduling bound")

    def _resume_knowledge(self, work_item_id: str, reason: str) -> None:
        prefix, gap_id, routing_sha256 = [*reason.split(":", 2), "", ""][:3]
        if prefix != "KNOWLEDGE_GAP":
            raise DeliveryQueuePending("WorkItem requires a verified external resume signal")
        gap = self.records.get("gaps", gap_id, KnowledgeGap)
        gap.validate_integrity()
        route = self.records.get("gap-routes", gap_id, KnowledgeGapRouting)
        if (
            route.gap_id != gap_id
            or route.routing_sha256 != routing_sha256
            or route.routing_sha256
            != digest(route.model_dump(mode="json", exclude={"routing_sha256"}))
        ):
            raise QueueCorruption("knowledge wait receipt changed")
        resolution = self.records.find("gap-resolutions", gap_id, KnowledgeResolution)
        if resolution is None:
            raise KnowledgeGapRaised(gap)
        resolution.validate_integrity()
        item = self.queue.get(work_item_id)
        if (
            resolution.gap_id != gap_id
            or resolution.previous_run_id != gap.binding.run_id
            or gap.binding.task_id != item.task_id
            or route.waiting_status != item.status.value
            or gap.binding.role.value != item.role.value
            or gap.binding.repository_ids != (item.repository_id,)
        ):
            raise QueueConflict("knowledge resolution belongs to another queued run")
        self.queue.make_ready(work_item_id, now=datetime.now(UTC))


def _log_uncertain_chain(task_id: str, error: BaseException) -> None:
    """Record which check made an execution unconfirmable (types, messages, frames)."""
    import logging
    import traceback

    links: list[str] = []
    current: BaseException | None = error
    while current is not None and len(links) < 6:
        frames = traceback.extract_tb(current.__traceback__)[-3:]
        where = ", ".join(f"{frame.filename.rsplit('/', 1)[-1]}:{frame.lineno}" for frame in frames)
        links.append(f"{type(current).__name__}({str(current)[:160]}) at {where}")
        current = current.__cause__ or current.__context__
    logging.getLogger(__name__).warning(
        "%s execution uncertain or rejected: %s", task_id, " <- ".join(links)
    )
