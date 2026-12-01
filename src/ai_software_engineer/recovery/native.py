"""Read original production delivery facts without preparing or restarting anything.

This is source inspection, NOT a complete recovery authorization/fresh-target verifier.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import TypeAdapter
from pymysql.cursors import DictCursor

from ai_software_engineer.agents import FileModelRouteAttemptStore, ModelRouteAttempt
from ai_software_engineer.agents.fallback import RouteAttemptOutcome, model_route_root
from ai_software_engineer.artifacts import FileArtifactStore
from ai_software_engineer.artifacts.store import artifact_digest
from ai_software_engineer.config import ProductionConfig
from ai_software_engineer.context import FileContextStore
from ai_software_engineer.design import FileDesignRecordStore
from ai_software_engineer.domain import (
    AgentPermissions,
    AgentRole,
    CoderProgressArtifact,
    ExecutionPlan,
    ProductSpec,
    ProductSpecApproval,
    ProjectPreparation,
    ProjectRequest,
    Task,
    TaskStatus,
    TechnicalDesign,
)
from ai_software_engineer.domain.event import StateEvent
from ai_software_engineer.domain.identity import ContextId, RunId
from ai_software_engineer.domain.project_delivery import validate_stage_chain
from ai_software_engineer.domain.task import task_matches_dispatch
from ai_software_engineer.git import GitWorktreeManager, WorktreeSpec
from ai_software_engineer.git.policy import delivery_write_paths
from ai_software_engineer.manager.coder_scope_grants import effective_coder_allowed_paths
from ai_software_engineer.manager.context_capacity import ContextCapacityReceipt
from ai_software_engineer.manager.delivery import _delivery_id
from ai_software_engineer.manager.delivery_checkpoint import (
    DeliveryFailureCode,
    DeliveryStage,
    FileProjectDeliveryCheckpointStore,
    ProjectDeliveryCheckpoint,
    checkpoint_is_ancestor,
)
from ai_software_engineer.manager.dispatch import DeliveryAllocation, DispatchCommitRecord
from ai_software_engineer.manager.mysql_dispatch_authority import _decode_allocation
from ai_software_engineer.manager.production_backend import _designer_run_id
from ai_software_engineer.manager.store import FileProjectPreparationStore
from ai_software_engineer.multi_directory.history_observation import (
    JointRecordFacts,
    NativeHistoryJournal,
)
from ai_software_engineer.multi_directory.models import JointCheckpoint
from ai_software_engineer.multi_directory.production import DerivedStageInputs
from ai_software_engineer.multi_directory.retirement import (
    RequirementRetiredError,
    RequirementRetirementStore,
)
from ai_software_engineer.multi_directory.store import JointJournal
from ai_software_engineer.orchestration.retry import CODER_STALL_REASON
from ai_software_engineer.planning import FileExecutionPlanStore
from ai_software_engineer.product import FileProductRecordStore
from ai_software_engineer.project_workspace import ProjectWorkspace
from ai_software_engineer.read_record_scope import recovery_record_read_scope
from ai_software_engineer.recovery.allocation_lineage import (
    allocation_preparation_sha256,
    resolve_planner_dispatch,
)
from ai_software_engineer.recovery.baseline_source import (
    RecoveryBaselineEpoch,
    read_recovery_baseline_epochs,
    require_terminal_baseline_context,
    validate_pre_candidate_sources,
)
from ai_software_engineer.recovery.models import (
    CapturedChanges,
    ContextCapacityRecoveryInput,
    RecoveryRejected,
    RecoveryScope,
    RecoverySource,
    digest,
)
from ai_software_engineer.recovery.progress_source import (
    accepted_scope_progress,
    is_prior_progress_source,
    require_stopped_progress,
)
from ai_software_engineer.recovery.verification_snapshot import (
    CandidateRuntimeSnapshot,
    candidate_event,
    terminal_candidate_requires_coder_recovery,
    validate_candidate_snapshot,
)
from ai_software_engineer.redaction import source_inspection_scope
from ai_software_engineer.repository_workspace import RepositoryWorkspaceManifest
from ai_software_engineer.store.mysql_repository import (
    _decode_event,
    _decode_task,
    _non_negative_int,
    _text,
    open_mysql_connection,
)
from ai_software_engineer.team_workspace import TeamWorkspace, _read_regular, _reject_symlinks

if TYPE_CHECKING:
    from ai_software_engineer.orchestration.continuation_capture import CapturedMutations


@dataclass(frozen=True)
class NativeRecoverySource:
    source: RecoverySource
    permissions: AgentPermissions
    denied_paths: tuple[str, ...]
    preparation: ProjectPreparation
    product: ProductSpec
    approval: ProductSpecApproval
    design: TechnicalDesign
    plan: ExecutionPlan
    request: ProjectRequest
    task: Task
    worktree_revision: str
    accepted_progress: CoderProgressArtifact | None = None
    capacity_receipt: ContextCapacityReceipt | None = None
    capacity_input: ContextCapacityRecoveryInput | None = None
    # Supplied only by dedicated UNKNOWN settlement readers. These immutable
    # captures describe the real old worktree, never an Agent result.
    stopped_unknown_capture: CapturedMutations | None = None
    contained_unknown_capture: CapturedMutations | None = None
    route_transition_capture: CapturedChanges | None = None


def _is_recoverable_terminal_coder_route(
    route: ModelRouteAttempt,
    task: Task,
    checkpoint: ProjectDeliveryCheckpoint,
    events: tuple[StateEvent, ...] = (),
) -> bool:
    if is_prior_progress_source(route, task, checkpoint, events):
        return True
    if (
        route.task_id != task.id
        or route.role is not AgentRole.CODER
        or route.result.attempt != task.attempts
    ):
        return False
    if route.outcome is RouteAttemptOutcome.FAILED:
        return True
    artifact = route.result.artifact
    return (
        route.outcome is RouteAttemptOutcome.SUCCEEDED
        and isinstance(artifact, CoderProgressArtifact)
        and artifact.content.checkpoint_sequence == task.attempts
        and (
            task.work_budget_exhausted
            # ASE stopped a Coder that kept requesting continuation without progress.
            or checkpoint.failure_summary == CODER_STALL_REASON
        )
        and checkpoint.failure_code is DeliveryFailureCode.RETRY_BUDGET_EXHAUSTED
    )


class NativeRecoverySourceReader:
    def __init__(self, config: ProductionConfig, environment: Mapping[str, str]) -> None:
        self._config = config
        self._environment = dict(environment)
        self._parent_journals: dict[Path, JointJournal] = {}

    def _parent_journal(self, project: ProjectWorkspace) -> JointJournal:
        journal = self._parent_journals.get(project.requirements_root)
        if journal is None:
            journal = JointJournal(project.requirements_root, read_only=True)
            self._parent_journals[project.requirements_root] = journal
        return journal

    @source_inspection_scope()
    @recovery_record_read_scope()
    def inspect(
        self, scope: RecoveryScope, *, failed_run_id: str | None, failed_context_id: str
    ) -> NativeRecoverySource:
        try:
            if failed_run_id is None:
                raise RecoveryRejected("ordinary recovery requires its exact original Run")
            scope = RecoveryScope.model_validate(scope.to_wire())
            TypeAdapter(RunId).validate_python(failed_run_id)
            TypeAdapter(ContextId).validate_python(failed_context_id)
            return self._inspect(scope, failed_run_id, failed_context_id)
        except RequirementRetiredError as error:
            raise RecoveryRejected(str(error)) from error
        except Exception as error:
            # Public diagnostic never includes native prose, provider output, or a DSN.
            raise RecoveryRejected(
                "original delivery facts are missing, unsafe or inconsistent"
            ) from error

    @source_inspection_scope()
    @recovery_record_read_scope()
    def discover_failed_coder(self, scope: RecoveryScope) -> NativeRecoverySource:
        """Locate the one recoverable terminal Coder run for a pre-candidate Delivery."""
        try:
            scope = RecoveryScope.model_validate(scope.to_wire())
            team = TeamWorkspace.initialize(
                self._config.platform_root,
                team_id=scope.team_id,
                name=self._config.team_name,
                read_only=True,
            )
            project, repository = team.project_registry().locate_repository(scope.repository_id)
            _require_native_active(
                project, scope.delivery_id, journal=self._parent_journal(project)
            )
            root = repository.root
            journal = FileProjectDeliveryCheckpointStore(
                root / "state/project-deliveries", read_only=True
            )
            history = journal.list(scope.delivery_id)
            checkpoint = history[-1]
            task, _, _, _, events = self._sql(
                checkpoint, history, sidecar=root, project_id=project.manifest.project_id
            )
            routes_root = model_route_root(root)
            _reject_symlinks(routes_root)
            store = FileModelRouteAttemptStore(routes_root, read_only=True)
            candidates: list[tuple[str, str]] = []
            for directory in sorted(routes_root.iterdir()):
                if directory.is_symlink() or not directory.is_dir():
                    raise ValueError("unsafe model route entry")
                run_id = TypeAdapter(RunId).validate_python(directory.name)
                attempts = store.list_for_run(run_id)
                if not attempts:
                    # A genuinely empty container has no sealed route facts. It
                    # proves neither a failed Run nor that execution never began.
                    if any(directory.iterdir()):
                        raise ValueError("nonempty model route directory has no sealed routes")
                    continue
                final = attempts[-1]
                if (
                    final.task_id == task.id
                    and final.role is AgentRole.CODER
                    and _is_recoverable_terminal_coder_route(final, task, checkpoint, events)
                ):
                    candidates.append((run_id, final.result.context_manifest_id))
            if len(candidates) != 1:
                raise ValueError("recoverable Coder run is missing or ambiguous")
            run_id, context_id = candidates[0]
            return self._inspect(scope, run_id, context_id)
        except RequirementRetiredError as error:
            raise RecoveryRejected(str(error)) from error
        except Exception as error:
            raise RecoveryRejected(
                "recoverable Coder identity is missing, unsafe or ambiguous"
            ) from error

    def _inspect(self, scope: RecoveryScope, run_id: str, context_id: str) -> NativeRecoverySource:
        if scope.team_id != self._config.team_id:
            raise ValueError("team mismatch")
        team = TeamWorkspace.initialize(
            self._config.platform_root,
            team_id=scope.team_id,
            name=self._config.team_name,
            read_only=True,
        )
        project, repository = team.project_registry().locate_repository(scope.repository_id)
        _require_native_active(project, scope.delivery_id, journal=self._parent_journal(project))
        root = repository.root
        for relative in (
            "state/product",
            "state/design",
            "state/planning",
            "contexts",
            "runs",
            "policy",
        ):
            _reject_symlinks(root / relative)
        manifest = RepositoryWorkspaceManifest.model_validate_json(
            _read_regular(root / "workspace.json", 64_000)
        )
        manifest.validate_binding(root)
        if (
            manifest.repository_id != scope.repository_id
            or manifest.repository_root != scope.repository_root
        ):
            raise ValueError("project scope mismatch")
        journal = FileProjectDeliveryCheckpointStore(
            root / "state/project-deliveries", read_only=True
        )
        history = journal.list(scope.delivery_id)
        cp = history[-1]
        intake = journal.get_intake(scope.delivery_id)
        if (
            cp.repository_id != scope.repository_id
            or cp.repository_root != scope.repository_root
            or intake.repository_id != scope.repository_id
            or intake.repository_root != scope.repository_root
            or cp.stage is not DeliveryStage.BLOCKED
            or cp.task_status is not TaskStatus.BLOCKED
            or cp.candidate_revision is not None
        ):
            raise ValueError("not a failed pre-candidate delivery")
        task, revision, dispatch, planner_dispatch, events = self._sql(
            cp, history, sidecar=root, project_id=project.manifest.project_id
        )
        baseline_epochs = read_recovery_baseline_epochs(
            root, task, scope, project_id=project.manifest.project_id
        )
        stages = read_approved_stages(
            self._config,
            root,
            scope,
            cp,
            task,
            planner_dispatch,
            current_dispatch=dispatch,
        )
        preparation, product, approval = stages.preparation, stages.product, stages.approval
        design, plan = stages.design, stages.plan
        parent_id, parent_sha = _parent(team, cp, approval, journals=self._parent_journals)
        _reject_symlinks(root / "contexts" / f"{context_id}.json")
        # Bounded regular-file preflight prevents a FIFO/oversized Context read.
        _read_regular(root / "contexts" / f"{context_id}.json", 8_000_000)
        context = FileContextStore(root / "contexts", read_only=True).get(context_id)
        route_directory = model_route_root(root) / run_id
        _reject_symlinks(route_directory)
        for path in route_directory.glob("*.json"):
            _read_regular(path, 8_000_000)
        routes = FileModelRouteAttemptStore(model_route_root(root), read_only=True).list_for_run(
            run_id
        )
        if not routes:
            raise ValueError("missing terminal Coder route")
        if tuple(route.route_index for route in routes) != tuple(range(1, len(routes) + 1)):
            raise ValueError("failed route history has gaps")
        final_route = routes[-1]
        worktree_revision = final_route.result.source_revision
        for route in routes:
            route.validate_integrity()
            result = route.result
            if (
                route.role is not AgentRole.CODER
                or route.task_id != task.id
                or result.context_manifest_id != context_id
                or result.source_revision != worktree_revision
                or result.attempt != final_route.result.attempt
                or (route is not final_route and route.outcome is not RouteAttemptOutcome.FALLBACK)
            ):
                raise ValueError("route does not belong to terminal Coder")
        if not _is_recoverable_terminal_coder_route(final_route, task, cp, events):
            raise ValueError("terminal Coder route is not recoverable")
        if worktree_revision != events[-1].source_revision:
            raise ValueError("terminal Coder source differs from its StateEvent")
        if (
            context.task_id != task.id
            or context.role is not AgentRole.CODER
            or context.source_revision != worktree_revision
            or context.attempt != final_route.result.attempt
        ):
            raise ValueError("failed context mismatch")
        if final_route.result.attempt != task.attempts:
            require_stopped_progress(self._config, self._environment, root, task, final_route)
            progress = final_route.result.artifact
            if not isinstance(progress, CoderProgressArtifact):
                raise ValueError("missing prior progress")
            sealed = FileArtifactStore(root / "artifacts", read_only=True).get(progress.artifact_id)
            if artifact_digest(sealed) != artifact_digest(progress):
                raise ValueError("prior progress does not match sealed artifact")
            manager = GitWorktreeManager(
                scope.repository_root,
                Path(self._config.platform_root) / "worktrees" / scope.repository_id,
                branch_names={task.id: task.branch_name},
            )
            worktree = manager.recover(
                WorktreeSpec(
                    task_id=task.id,
                    role=AgentRole.CODER,
                    attempt=1,
                    source_revision=worktree_revision,
                )
            )
            snapshot = manager.inspect(worktree)
            if (
                snapshot.head_revision != progress.source_revision
                or snapshot.changed_paths
                != tuple(sorted(f.path for f in progress.content.changed_files))
            ):
                raise ValueError("prior progress worktree inventory changed")
        policy_sections = [s for s in context.sections if s.name == "policy"]
        if len(policy_sections) != 1:
            raise ValueError("missing exact policy section")
        policy = json.loads(policy_sections[0].content)
        denied = TypeAdapter(tuple[str, ...]).validate_python(policy.pop("denied_paths"))
        permissions = AgentPermissions.model_validate(policy)
        if (
            permissions.can_merge
            or permissions.can_change_state
            or task.constraints is None
            or permissions.write_paths
            != delivery_write_paths(effective_coder_allowed_paths(root / "state", task))
        ):
            raise ValueError("Coder permissions differ from dispatch")
        baseline = require_terminal_baseline_context(
            root,
            task,
            context,
            baseline_epochs,
            run_id=run_id,
            request_sha256=final_route.request_sha256,
            attempt=final_route.result.attempt,
            source_revision=worktree_revision,
        )
        source = RecoverySource(
            scope=scope,
            task_id=task.id,
            task_revision=revision,
            task_sha256=digest(task.to_wire()),
            checkpoint_sha256=cp.checkpoint_sha256,
            dispatch_sha256=dispatch.dispatch_sha256,
            preparation_sha256=preparation.preparation_sha256,
            product_spec_sha256=product.product_spec_sha256,
            approval_sha256=approval.approval_sha256,
            technical_design_sha256=design.technical_design_sha256,
            execution_plan_sha256=plan.execution_plan_sha256,
            failed_run_id=run_id,
            failed_context_id=context_id,
            base_revision=task.base_ref,
            execution_baseline_sha256=baseline.binding_sha256 if baseline else None,
            execution_base_revision=baseline.execution_base_ref if baseline else None,
            parent_delivery_id=parent_id,
            parent_checkpoint_sha256=parent_sha,
        )
        if journal.list(scope.delivery_id) != history or self._sql(
            cp, history, sidecar=root, project_id=project.manifest.project_id
        ) != (
            task,
            revision,
            dispatch,
            planner_dispatch,
            events,
        ):
            raise ValueError("source changed during inspection")
        if (
            read_recovery_baseline_epochs(root, task, scope, project_id=project.manifest.project_id)
            != baseline_epochs
        ):
            raise ValueError("execution baseline history changed during inspection")
        if (
            read_approved_stages(
                self._config,
                root,
                scope,
                cp,
                task,
                planner_dispatch,
                current_dispatch=dispatch,
            )
            != stages
        ):
            raise ValueError("approved request changed during inspection")
        if _parent(team, cp, approval, journals=self._parent_journals) != (parent_id, parent_sha):
            raise ValueError("parent changed during inspection")
        accepted_progress = accepted_scope_progress(root, task, events, worktree_revision)
        return NativeRecoverySource(
            source,
            permissions,
            denied,
            preparation,
            product,
            approval,
            design,
            plan,
            stages.request,
            task,
            worktree_revision,
            accepted_progress,
        )

    def _sql(
        self,
        cp: ProjectDeliveryCheckpoint,
        history: tuple[ProjectDeliveryCheckpoint, ...],
        *,
        sidecar: Path | None = None,
        project_id: str | None = None,
    ) -> tuple[Task, int, DeliveryAllocation, DispatchCommitRecord, tuple[StateEvent, ...]]:
        if cp.task_id is None or cp.dispatch_commit_id is None:
            raise ValueError("missing materialized Task")
        if not history or history[-1] != cp:
            raise ValueError("Delivery checkpoint history is incomplete")
        connection = open_mysql_connection(self._config.require_mysql_dsn(self._environment))
        try:
            with connection.cursor(DictCursor) as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
                allocations: dict[str, DeliveryAllocation] = {}
                for historic in history:
                    commit_id = historic.dispatch_commit_id
                    if commit_id is None or commit_id in allocations:
                        continue
                    cursor.execute("SELECT * FROM dispatch_commits WHERE id = %s", (commit_id,))
                    row = cursor.fetchone()
                    if row is None:
                        raise ValueError("missing dispatch history")
                    allocation = _decode_allocation(row)
                    if (
                        allocation.id != commit_id
                        or allocation.dispatch_sha256 != historic.dispatch_commit_sha256
                        or allocation.repository_id != historic.repository_id
                        or allocation.task_id != historic.task_id
                    ):
                        raise ValueError("dispatch history mismatch")
                    allocations[commit_id] = allocation
                dispatch = allocations[cp.dispatch_commit_id]
                planner_dispatch = resolve_planner_dispatch(dispatch, allocations, history)
                cursor.execute("SELECT * FROM tasks WHERE id = %s", (cp.task_id,))
                row = cursor.fetchone()
                if row is None:
                    raise ValueError("missing Task")
                task = _decode_task(cp.task_id, _text(row, "payload_json"))
                revision = _non_negative_int(row, "revision")
                if (
                    task.status is not TaskStatus.BLOCKED
                    or _text(row, "status") != task.status.value
                    or not 1 <= task.attempts <= task.max_attempts
                    or revision != cp.task_revision
                    or not task_matches_dispatch(task, dispatch.task)
                    or dispatch.task_id != cp.task_id
                    or dispatch.repository_id != cp.repository_id
                    or dispatch.task.repository != cp.repository_root
                    or dispatch.dispatch_sha256 != cp.dispatch_commit_sha256
                ):
                    raise ValueError("Task dispatch mismatch")
                cursor.execute(
                    "SELECT * FROM state_events WHERE task_id = %s ORDER BY revision", (cp.task_id,)
                )
                rows = cursor.fetchall()
                if [r["revision"] for r in rows] != list(range(1, revision + 1)):
                    raise ValueError("event revision gap")
                previous = TaskStatus.NEW
                previous_attempt = 0
                events = []
                for event_row in rows:
                    event = _decode_event(_text(event_row, "payload_json"))
                    if (
                        event.task_id != task.id
                        or event.event_id != event_row["event_id"]
                        or event.from_status is not previous
                        or event.attempt < max(previous_attempt, 1)
                        or event.attempt > task.attempts
                    ):
                        raise ValueError("event chain mismatch")
                    events.append(event)
                    previous = event.to_status
                    previous_attempt = event.attempt
                if (
                    not rows
                    or previous is not TaskStatus.BLOCKED
                    or event.attempt != task.attempts
                    or event.from_status
                    not in {TaskStatus.IMPLEMENTING, TaskStatus.CONTINUE_REQUIRED}
                    or (
                        event.from_status is TaskStatus.CONTINUE_REQUIRED
                        and cp.failure_code is not DeliveryFailureCode.RETRY_BUDGET_EXHAUSTED
                    )
                ):
                    raise ValueError("not an interrupted Coder")
                event_tuple = tuple(events)
                try:
                    candidate_event(event_tuple)
                except RecoveryRejected:
                    if sidecar is None or project_id is None:
                        team = TeamWorkspace.initialize(
                            self._config.platform_root,
                            team_id=self._config.team_id,
                            name=self._config.team_name,
                            read_only=True,
                        )
                        project, repository = team.project_registry().locate_repository(
                            cp.repository_id
                        )
                        sidecar = repository.root
                        project_id = project.manifest.project_id
                    scope = RecoveryScope(
                        team_id=self._config.team_id,
                        repository_id=cp.repository_id,
                        repository_root=cp.repository_root,
                        delivery_id=cp.delivery_id,
                    )
                    epochs = read_recovery_baseline_epochs(
                        sidecar, task, scope, project_id=project_id
                    )
                    self._validate_pre_candidate_sources(task, event_tuple, epochs)
                else:
                    snapshot = CandidateRuntimeSnapshot(
                        task=task,
                        revision=revision,
                        dispatch=dispatch,
                        planner_dispatch=planner_dispatch,
                        events=event_tuple,
                    )
                    validate_candidate_snapshot(cp, snapshot)
                    if not terminal_candidate_requires_coder_recovery(task, event_tuple):
                        raise ValueError("candidate has no interrupted post-feedback Coder work")
                return task, revision, dispatch, planner_dispatch, event_tuple
        finally:
            connection.rollback()
            connection.close()

    @staticmethod
    def _validate_pre_candidate_sources(
        task: Task,
        events: tuple[StateEvent, ...],
        epochs: tuple[RecoveryBaselineEpoch, ...],
    ) -> None:
        """Strict ordinary source validation; specialized readers own compatibility."""
        validate_pre_candidate_sources(task, events, epochs)


@dataclass(frozen=True)
class NativeApprovedStages:
    preparation: ProjectPreparation
    product: ProductSpec
    approval: ProductSpecApproval
    design: TechnicalDesign
    plan: ExecutionPlan
    request: ProjectRequest


def read_approved_stages(
    config: ProductionConfig,
    root: Path,
    scope: RecoveryScope,
    cp: ProjectDeliveryCheckpoint,
    task: Task,
    dispatch: DispatchCommitRecord,
    *,
    current_dispatch: DeliveryAllocation | None = None,
) -> NativeApprovedStages:
    """Shared native approval-chain validation; no prepare or Task mutation."""
    product_store = FileProductRecordStore(root / "state/product", read_only=True)
    design_store = FileDesignRecordStore(root / "state/design", read_only=True)
    planner_store = FileExecutionPlanStore(root / "state/planning", read_only=True)
    if cp.product_spec_id is None or cp.approval_id is None:
        raise ValueError("missing approved product")
    product = product_store.find_product_spec(cp.product_spec_id)
    approval = product_store.find_approval(cp.approval_id)
    if product is None or approval is None:
        raise ValueError("missing native product approval")
    design_run = design_store.get_run(_designer_run_id(cp.delivery_id))
    design_cp = design_store.get_checkpoint(design_run.run_id)
    design = design_run.technical_design
    planner_run = planner_store.get_run(dispatch.planner_run_id)
    planner_cp = planner_store.get_checkpoint(dispatch.planner_run_id)
    plan = planner_store.get_execution_plan(dispatch.execution_plan_id)
    ready = product_store.current_request_revision(dispatch.project_request_id)
    if design is None or design_run.planning_authorization is None:
        raise ValueError("missing completed design")
    if (
        design_store.get_design(design.id) != design
        or design_cp.run_record_sha256 != design_run.run_record_sha256
        or design_cp.technical_design_sha256 != design.technical_design_sha256
        or design_cp.checkpoint_sha256 != dispatch.design_checkpoint_sha256
        or planner_run.design_checkpoint_sha256 != design_cp.checkpoint_sha256
        or planner_run.input_request_revision_sha256 != design_cp.request_revision_sha256
        or planner_run.planning_authorization_sha256
        != design_run.planning_authorization.authorization_sha256
        or planner_run.run_record_sha256 != dispatch.planner_run_record_sha256
        or planner_run.ready_request_revision != ready
        or planner_run.execution_plan != plan
        or planner_cp.run_record_sha256 != planner_run.run_record_sha256
        or planner_cp.checkpoint_sha256 != dispatch.planner_checkpoint_sha256
        or planner_cp.ready_request_revision_sha256 != ready.request_revision_sha256
        or dispatch.ready_request_revision_sha256 != ready.request_revision_sha256
        or dispatch.ready_request_revision != ready.revision
    ):
        raise ValueError("upstream commit chain mismatch")
    preparation = _preparation(root, scope.repository_id, ready.request.preparation_sha256)
    validate_stage_chain(preparation, ready.request, product, approval, design, plan)
    if (
        preparation.repository_root != scope.repository_root
        or preparation.repository_workspace_root != str(root)
        or preparation.team_root
        != str(
            TeamWorkspace.initialize(
                config.platform_root,
                team_id=config.team_id,
                name=config.team_name,
                read_only=True,
            ).root
        )
        or allocation_preparation_sha256(
            current_dispatch or dispatch, preparation.preparation_sha256
        )
        != cp.preparation_sha256
        or product.product_spec_sha256 != cp.product_spec_sha256
        or approval.approval_sha256 != cp.approval_sha256
        or design.technical_design_sha256 != cp.technical_design_sha256
        or plan.execution_plan_sha256 != cp.execution_plan_sha256
        or cp.request_id != ready.request.id
        or task.acceptance_criteria != product.acceptance_criteria
    ):
        raise ValueError("checkpoint stage references mismatch")
    if product_store.current_request_revision(ready.request.id) != ready:
        raise ValueError("approved request changed during inspection")
    return NativeApprovedStages(preparation, product, approval, design, plan, ready.request)


def _preparation(root: Path, repository_id: str, expected: str) -> ProjectPreparation:
    policy = root / "policy"
    _reject_symlinks(policy)
    directories = (policy, *sorted(policy.glob("preparations-*")))
    matches: list[ProjectPreparation] = []
    for directory in directories:
        _reject_symlinks(directory)
        path = directory / f"project-preparation-{repository_id}.json"
        if not path.exists() and not path.is_symlink():
            continue
        _read_regular(path, 1_000_000)
        record = FileProjectPreparationStore(directory, read_only=True).get(repository_id)
        if record.preparation_sha256 == expected:
            matches.append(record)
    if len(matches) != 1:
        raise ValueError("missing or ambiguous original preparation")
    return matches[0]


@dataclass(slots=True)
class _NativeRequirementHistory:
    """Keep only private latest checkpoints during one ownership observation.

    Every new observation creates a new instance and rereads every journal byte.
    The compact native port shares only scoped exact-byte edge receipts; ordinary
    Journal callers retain their existing full-history behavior. Historical child
    projections and full heads are private observation-local results, never cached
    current ownership or authorization conclusions.
    """

    journal: JointJournal
    _currents: dict[str, JointCheckpoint | None] = field(default_factory=dict)

    def _preflight(self, delivery_id: str) -> None:
        directory = self.journal.directory(delivery_id)
        _reject_symlinks(directory)
        for path in directory.glob("*.json"):
            _read_regular(path, 8_000_000)

    def history(self, delivery_id: str) -> tuple[JointCheckpoint, ...]:
        self._preflight(delivery_id)
        history = self.journal.history(delivery_id)
        self._currents[delivery_id] = history[-1] if history else None
        return history

    def native_child_history(self, delivery_id: str) -> tuple[JointRecordFacts, ...]:
        if isinstance(self.journal, NativeHistoryJournal):
            prefix = self.journal.native_prefix(delivery_id)
            self._currents[delivery_id] = prefix.current
            return prefix.records
        return tuple(JointRecordFacts.from_checkpoint(item) for item in self.history(delivery_id))

    def current(self, delivery_id: str) -> JointCheckpoint | None:
        if delivery_id not in self._currents:
            if isinstance(self.journal, NativeHistoryJournal):
                self._currents[delivery_id] = self.journal.native_prefix(delivery_id).current
            else:
                self._preflight(delivery_id)
                self._currents[delivery_id] = self.journal.current(delivery_id)
        return self._currents[delivery_id]


def _require_native_active(
    project: ProjectWorkspace,
    delivery_id: str,
    *,
    journal: JointJournal | None = None,
    history: _NativeRequirementHistory | None = None,
) -> None:
    snapshot = history or _NativeRequirementHistory(
        journal or JointJournal(project.requirements_root, read_only=True)
    )
    RequirementRetirementStore(
        project.requirements_root,
        team_id=project.team.manifest.team_id,
        team_manifest_sha256=project.team.manifest.manifest_sha256,
        project_id=project.manifest.project_id,
        project_manifest_sha256=project.manifest.manifest_sha256,
        read_only=True,
    ).require_native_active(delivery_id, snapshot)


def _parent(
    team: TeamWorkspace,
    cp: ProjectDeliveryCheckpoint,
    approval: ProductSpecApproval,
    *,
    journals: dict[Path, JointJournal] | None = None,
) -> tuple[str | None, str | None]:
    project, repository = team.project_registry().locate_repository(cp.repository_id)
    journal = journals.get(project.requirements_root) if journals is not None else None
    if journal is None:
        journal = JointJournal(project.requirements_root, read_only=True)
        if journals is not None:
            journals[project.requirements_root] = journal
    # Retirement and parent search consume the same complete prefix, but the
    # later _parent observation starts over and observes new tails/retirements.
    history = _NativeRequirementHistory(journal)
    _require_native_active(project, cp.delivery_id, history=history)
    matches: list[tuple[str, str]] = []
    for directory in sorted(project.requirements_root.glob("delivery_multi_*")):
        _reject_symlinks(directory)
        parent = history.current(directory.name)
        if parent is None:
            continue
        if (
            parent.team_id != team.manifest.team_id
            or parent.team_manifest_sha256 != team.manifest.manifest_sha256
            or parent.project_id != project.manifest.project_id
            or parent.project_manifest_sha256 != project.manifest.manifest_sha256
        ):
            raise ValueError("joint team mismatch")
        if parent.plan is None or parent.design is None:
            continue
        for unit in parent.plan.units:
            derived = DerivedStageInputs(parent, unit.unit_id)
            if (
                _delivery_id(
                    derived.root,
                    derived.requirement,
                    namespace=parent.project_id,
                )
                != cp.delivery_id
            ):
                continue
            children = [
                child for child in parent.children if child.checkpoint.delivery_id == cp.delivery_id
            ]
            child_is_ancestor = False
            if len(children) == 1:
                native_history = FileProjectDeliveryCheckpointStore(
                    repository.root / "state/project-deliveries",
                    read_only=True,
                ).list(cp.delivery_id)
                child_is_ancestor = (
                    bool(native_history)
                    and native_history[-1] == cp
                    and checkpoint_is_ancestor(native_history, children[0].checkpoint)
                )
            if (
                parent.stage != "BLOCKED"
                or len(children) != 1
                or not child_is_ancestor
                or approval.operator_id != "joint-human-approval-delegation"
                or approval.rationale != derived.approval_reference
            ):
                raise ValueError("joint approval delegation mismatch")
            matches.append((parent.delivery_id, parent.checkpoint_sha256))
    if len(matches) > 1 or (
        not matches and approval.operator_id == "joint-human-approval-delegation"
    ):
        raise ValueError("missing or ambiguous parent")
    return matches[0] if matches else (None, None)
