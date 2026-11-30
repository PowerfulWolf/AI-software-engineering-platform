"""T010 retry, routing and restart-recovery tests through public seams."""

from contextlib import suppress
from pathlib import Path

import pytest

from ai_software_engineer.agents import (
    AgentErrorCode,
    AgentFailure,
    AgentRequest,
    AgentResult,
    AgentRunStatus,
)
from ai_software_engineer.artifacts import FileArtifactStore
from ai_software_engineer.domain import (
    AgentRole,
    Artifact,
    CoderProgressArtifact,
    ImplementationReportArtifact,
    QaReportStatus,
    QaTestStatus,
    Task,
    TaskStatus,
)
from ai_software_engineer.orchestration import (
    BlockedResult,
    FileRunContextBuilder,
    RetryDeliveryResult,
    RetryingOrchestrator,
    SerialOrchestrator,
    UnexpectedVerdict,
)
from ai_software_engineer.store import SqliteTaskRepository
from tests.domain.factories import (
    make_coder_progress_artifact,
    make_implementation_artifact,
    make_plan_artifact,
    make_qa_artifact,
    make_review_artifact,
)
from tests.orchestration.test_runner import (
    FixedIdentityFactory,
    _clock,
    _definitions,
    _task,
)


class AttemptIdentityFactory(FixedIdentityFactory):
    """Identity fixture that gives every retry a distinct run identity."""

    def new_run_id(self, task_id: str, role: AgentRole, attempt: int) -> str:
        del task_id
        return f"run_{role.value}_{attempt:02d}"


class ScriptedAdapter:
    """Small deterministic adapter that materializes valid artifacts from each request."""

    def __init__(
        self,
        *,
        coder_timeouts: tuple[int, ...] = (),
        coder_progress: tuple[int, ...] = (),
        qa_failures: tuple[int, ...] = (),
        qa_environment_errors: tuple[int, ...] = (),
    ) -> None:
        self.coder_timeouts = set(coder_timeouts)
        self.coder_progress = set(coder_progress)
        self.qa_failures = set(qa_failures)
        self.qa_environment_errors = set(qa_environment_errors)
        self.requests: list[AgentRequest] = []

    def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        if request.role is AgentRole.CODER and request.attempt in self.coder_timeouts:
            return AgentResult(
                run_id=request.run_id,
                task_id=request.task_id,
                role=request.role,
                attempt=request.attempt,
                source_revision=request.source_revision,
                context_manifest_id=request.context_manifest_id,
                status=AgentRunStatus.TIMED_OUT,
                error=AgentFailure(
                    code=AgentErrorCode.TIMEOUT,
                    message="simulated timeout",
                    transient=True,
                ),
            )
        artifact = self._artifact(request)
        return AgentResult(
            run_id=request.run_id,
            task_id=request.task_id,
            role=request.role,
            attempt=request.attempt,
            source_revision=request.source_revision,
            context_manifest_id=request.context_manifest_id,
            status=AgentRunStatus.SUCCEEDED,
            artifact=artifact,
        )

    def _artifact(self, request: AgentRequest) -> Artifact:
        if request.role is AgentRole.ORCHESTRATOR:
            return make_plan_artifact().model_copy(
                update={
                    "task_id": request.task_id,
                    "source_revision": request.source_revision,
                    "context_manifest_id": request.context_manifest_id,
                    "producer": make_plan_artifact().producer.model_copy(
                        update={"run_id": request.run_id}
                    ),
                }
            )
        if request.role is AgentRole.CODER:
            if request.attempt in self.coder_progress:
                template = make_coder_progress_artifact()
                return template.model_copy(
                    update={
                        "artifact_id": f"art_progress_{request.attempt:03d}",
                        "task_id": request.task_id,
                        "source_revision": request.source_revision,
                        "context_manifest_id": request.context_manifest_id,
                        "parent_artifact_ids": request.input_artifact_ids,
                        "supersedes": (
                            request.continuation_checkpoint_id
                            if request.continuation_checkpoint_id is not None
                            else None
                        ),
                        "producer": template.producer.model_copy(update={"run_id": request.run_id}),
                        "content": template.content.model_copy(
                            update={"checkpoint_sequence": request.attempt}
                        ),
                    }
                )
            candidate = ("b" if request.attempt == 1 else "c") * 40
            previous = (
                "art_impl_001"
                if any(
                    artifact_id.startswith(("art_qa_", "art_review_"))
                    for artifact_id in request.input_artifact_ids
                )
                else None
            )
            return make_implementation_artifact().model_copy(
                update={
                    "artifact_id": f"art_impl_{request.attempt:03d}",
                    "task_id": request.task_id,
                    "source_revision": candidate,
                    "context_manifest_id": request.context_manifest_id,
                    "parent_artifact_ids": request.input_artifact_ids,
                    "supersedes": previous,
                    "producer": make_implementation_artifact().producer.model_copy(
                        update={"run_id": request.run_id}
                    ),
                    "content": make_implementation_artifact().content.model_copy(
                        update={"commit_sha": candidate}
                    ),
                }
            )
        if request.role is AgentRole.QA:
            status = (
                QaReportStatus.FAIL
                if request.attempt in self.qa_failures
                or request.attempt in self.qa_environment_errors
                else QaReportStatus.PASS
            )
            content = make_qa_artifact().content.model_copy(update={"status": status})
            if request.attempt in self.qa_environment_errors:
                content = content.model_copy(
                    update={
                        "tests_run": tuple(
                            test.model_copy(update={"status": QaTestStatus.ERROR})
                            for test in content.tests_run
                        )
                    }
                )
            return make_qa_artifact().model_copy(
                update={
                    "artifact_id": f"art_qa_{request.attempt:03d}",
                    "task_id": request.task_id,
                    "source_revision": request.source_revision,
                    "context_manifest_id": request.context_manifest_id,
                    "parent_artifact_ids": (request.input_artifact_ids[1],),
                    "producer": make_qa_artifact().producer.model_copy(
                        update={"run_id": request.run_id}
                    ),
                    "content": content,
                }
            )
        return make_review_artifact().model_copy(
            update={
                "artifact_id": f"art_review_{request.attempt:03d}",
                "task_id": request.task_id,
                "source_revision": request.source_revision,
                "context_manifest_id": request.context_manifest_id,
                "parent_artifact_ids": (request.input_artifact_ids[2],),
                "producer": make_review_artifact().producer.model_copy(
                    update={"run_id": request.run_id}
                ),
            }
        )


class CrashAfterCheckpointOrchestrator(RetryingOrchestrator):
    """Crash fixture that stops only after the durable continuation event exists."""

    def _transition(self, *args: object, **kwargs: object) -> tuple[Task, str]:
        task, event_id = super()._transition(*args, **kwargs)  # type: ignore[arg-type]
        if task.status is TaskStatus.CONTINUE_REQUIRED:
            raise RuntimeError("simulated process crash after checkpoint")
        return task, event_id


def _runner(
    tmp_path: Path, adapter: ScriptedAdapter, *, max_attempts: int = 3
) -> tuple[Task, SqliteTaskRepository, RetryingOrchestrator]:
    repository_root = tmp_path / "project"
    repository_root.mkdir()
    task = _task(repository_root).model_copy(
        update={"max_attempts": max_attempts, "constraints": _task(repository_root).constraints}
    )
    if max_attempts != 3:
        task = task.model_copy(
            update={
                "constraints": task.constraints.model_copy(update={"max_attempts": max_attempts})
                if task.constraints is not None
                else None
            }
        )
    repository = SqliteTaskRepository(tmp_path / "state.sqlite3")
    repository.create(task)
    return (
        task,
        repository,
        RetryingOrchestrator(
            repository=repository,
            artifact_store=FileArtifactStore(tmp_path / "artifacts"),
            context_builder=FileRunContextBuilder(repository_root),
            agent_adapter=adapter,
            agent_definitions=_definitions(),
            identities=AttemptIdentityFactory(),
            clock=_clock,
        ),
    )


def test_transient_coder_timeout_retries_and_completes(tmp_path: Path) -> None:
    task, repository, runner = _runner(tmp_path, ScriptedAdapter(coder_timeouts=(1,)))
    try:
        result = runner.run_task(task.id)
        assert isinstance(result, RetryDeliveryResult)
        assert result.task.status is TaskStatus.DONE
        assert result.task.attempts == 2
        assert result.candidate_revision == "c" * 40
        assert result.artifact_ids == (
            "art_plan_001",
            "art_impl_002",
            "art_qa_002",
            "art_review_002",
        )
        assert tuple(event.attempt for event in repository.list_events(task.id)) == (1, 1, 2, 2, 2)
    finally:
        repository.close()


def test_coder_checkpoint_is_requeued_and_resumed_before_qa(tmp_path: Path) -> None:
    adapter = ScriptedAdapter(coder_progress=(1,))
    task, repository, runner = _runner(tmp_path, adapter)
    try:
        result = runner.run_task(task.id)

        assert isinstance(result, RetryDeliveryResult)
        assert result.task.status is TaskStatus.DONE
        assert result.task.attempts == 2
        coder_requests = tuple(
            request for request in adapter.requests if request.role is AgentRole.CODER
        )
        assert len(coder_requests) == 2
        assert coder_requests[0].continuation_checkpoint_id is None
        assert coder_requests[1].continuation_checkpoint_id == "art_progress_001"
        assert coder_requests[1].continuation_changed_paths == (
            "src/ai_software_engineer/domain/task.py",
        )
        assert tuple(event.to_status for event in repository.list_events(task.id)) == (
            TaskStatus.PLANNING,
            TaskStatus.IMPLEMENTING,
            TaskStatus.CONTINUE_REQUIRED,
            TaskStatus.QUEUED,
            TaskStatus.IMPLEMENTING,
            TaskStatus.QA,
            TaskStatus.REVIEW,
            TaskStatus.DONE,
        )
        persisted = runner._artifact_store.list_for_task(task.id)
        progress = next(item for item in persisted if item.artifact_id == "art_progress_001")
        assert isinstance(progress, CoderProgressArtifact)
        implementation = next(item for item in persisted if item.artifact_id == "art_impl_002")
        assert implementation.parent_artifact_ids == (
            "art_plan_001",
            "art_progress_001",
        )
    finally:
        repository.close()


def test_restart_resumes_a_durable_coder_checkpoint(tmp_path: Path) -> None:
    repository_root = tmp_path / "project"
    repository_root.mkdir()
    task = _task(repository_root)
    artifacts = FileArtifactStore(tmp_path / "artifacts")
    database = tmp_path / "state.sqlite3"
    with SqliteTaskRepository(database) as repository:
        repository.create(task)
        first = CrashAfterCheckpointOrchestrator(
            repository=repository,
            artifact_store=artifacts,
            context_builder=FileRunContextBuilder(repository_root),
            agent_adapter=ScriptedAdapter(coder_progress=(1,)),
            agent_definitions=_definitions(),
            identities=AttemptIdentityFactory(),
            clock=_clock,
        )
        with pytest.raises(RuntimeError, match="simulated process crash"):
            first.run_task(task.id)
        assert repository.get(task.id).status is TaskStatus.CONTINUE_REQUIRED

    with SqliteTaskRepository(database) as repository:
        adapter = ScriptedAdapter()
        resumed = RetryingOrchestrator(
            repository=repository,
            artifact_store=artifacts,
            context_builder=FileRunContextBuilder(repository_root),
            agent_adapter=adapter,
            agent_definitions=_definitions(),
            identities=AttemptIdentityFactory(),
            clock=_clock,
        )
        result = resumed.run_task(task.id)

        assert isinstance(result, RetryDeliveryResult)
        assert result.task.status is TaskStatus.DONE
        assert adapter.requests[0].role is AgentRole.CODER
        assert adapter.requests[0].attempt == 2
        assert adapter.requests[0].continuation_checkpoint_id == "art_progress_001"


def test_restart_does_not_skip_attempt_reserved_while_queued(tmp_path: Path) -> None:
    repository_root = tmp_path / "project"
    repository_root.mkdir()
    task = _task(repository_root)
    artifacts = FileArtifactStore(tmp_path / "artifacts")
    database = tmp_path / "state.sqlite3"
    with SqliteTaskRepository(database) as repository:
        repository.create(task)
        interrupted = CrashAfterCheckpointOrchestrator(
            repository=repository,
            artifact_store=artifacts,
            context_builder=FileRunContextBuilder(repository_root),
            agent_adapter=ScriptedAdapter(coder_progress=(1,)),
            agent_definitions=_definitions(),
            identities=AttemptIdentityFactory(),
            clock=_clock,
        )
        with pytest.raises(RuntimeError, match="simulated process crash"):
            interrupted.run_task(task.id)

        checkpoint = next(
            item
            for item in artifacts.list_for_task(task.id)
            if isinstance(item, CoderProgressArtifact)
        )
        queued, _ = RetryingOrchestrator(
            repository=repository,
            artifact_store=artifacts,
            context_builder=FileRunContextBuilder(repository_root),
            agent_adapter=ScriptedAdapter(),
            agent_definitions=_definitions(),
            identities=AttemptIdentityFactory(),
            clock=_clock,
        )._transition(
            repository.get(task.id),
            TaskStatus.QUEUED,
            reason="coder_continuation_queued",
            source_revision=checkpoint.source_revision,
            artifact_ids=(checkpoint.artifact_id,),
            attempt=1,
        )
        repository.record_attempt(queued.id, 2)

    with SqliteTaskRepository(database) as repository:
        adapter = ScriptedAdapter()
        resumed = RetryingOrchestrator(
            repository=repository,
            artifact_store=artifacts,
            context_builder=FileRunContextBuilder(repository_root),
            agent_adapter=adapter,
            agent_definitions=_definitions(),
            identities=AttemptIdentityFactory(),
            clock=_clock,
        )
        result = resumed.run_task(task.id)

        assert isinstance(result, RetryDeliveryResult)
        assert result.task.status is TaskStatus.DONE
        assert adapter.requests[0].attempt == 2
        assert result.task.attempts == 2


def test_qa_finding_routes_a_new_coder_with_superseding_lineage(tmp_path: Path) -> None:
    adapter = ScriptedAdapter(qa_failures=(1,))
    task, repository, runner = _runner(tmp_path, adapter)
    try:
        result = runner.run_task(task.id)
        assert result.task.status is TaskStatus.DONE
        assert result.task.attempts == 2
        assert result.artifact_ids[1] == "art_impl_002"
        persisted = runner._artifact_store.list_for_task(task.id)
        retry_impl = next(item for item in persisted if item.artifact_id == "art_impl_002")
        assert isinstance(retry_impl, ImplementationReportArtifact)
        assert retry_impl.supersedes == "art_impl_001"
        assert retry_impl.parent_artifact_ids == ("art_plan_001", "art_qa_001")
        coder_requests = tuple(
            request for request in adapter.requests if request.role is AgentRole.CODER
        )
        assert tuple(request.source_revision for request in coder_requests) == (
            task.base_ref,
            "b" * 40,
        )
        assert tuple(event.to_status for event in repository.list_events(task.id)) == (
            TaskStatus.PLANNING,
            TaskStatus.IMPLEMENTING,
            TaskStatus.QA,
            TaskStatus.IMPLEMENTING,
            TaskStatus.QA,
            TaskStatus.REVIEW,
            TaskStatus.DONE,
        )
    finally:
        repository.close()


def test_qa_environment_error_preserves_candidate_for_fresh_verification(
    tmp_path: Path,
) -> None:
    adapter = ScriptedAdapter(qa_environment_errors=(1,))
    task, repository, runner = _runner(tmp_path, adapter)
    try:
        result = runner.run_task(task.id)

        assert isinstance(result, BlockedResult)
        assert result.classification.value == "VERIFICATION_INCONCLUSIVE"
        assert result.candidate_revision == "b" * 40
        assert tuple(
            request.role for request in adapter.requests if request.role is AgentRole.CODER
        ) == (AgentRole.CODER,)
        assert result.task.status is TaskStatus.BLOCKED
        assert repository.list_events(task.id)[-1].artifact_ids == ("art_qa_001",)
    finally:
        repository.close()


def test_attempt_budget_exhaustion_returns_durable_blocked_result(tmp_path: Path) -> None:
    task, repository, runner = _runner(tmp_path, ScriptedAdapter(qa_failures=(1,)), max_attempts=1)
    try:
        result = runner.run_task(task.id)
        assert isinstance(result, BlockedResult)
        assert result.classification.value == "QA_FINDING"
        assert result.task.status is TaskStatus.BLOCKED
        assert repository.list_events(task.id)[-1].to_status is TaskStatus.BLOCKED
        assert repository.list_events(task.id)[-1].artifact_ids == ("art_qa_001",)
    finally:
        repository.close()


def test_restart_recovers_t009_qa_checkpoint_and_continues(tmp_path: Path) -> None:
    repository_root = tmp_path / "project"
    repository_root.mkdir()
    task = _task(repository_root)
    artifacts = FileArtifactStore(tmp_path / "artifacts")
    first_repository = SqliteTaskRepository(tmp_path / "state.sqlite3")
    first = SerialOrchestrator(
        repository=first_repository,
        artifact_store=artifacts,
        context_builder=FileRunContextBuilder(repository_root),
        agent_adapter=ScriptedAdapter(qa_failures=(1,)),
        agent_definitions=_definitions(),
        identities=AttemptIdentityFactory(),
        clock=_clock,
    )
    try:
        first_repository.create(task)
        with suppress(UnexpectedVerdict):
            first.run_task(task.id)
    finally:
        first_repository.close()

    with SqliteTaskRepository(tmp_path / "state.sqlite3") as repository:
        adapter = ScriptedAdapter()
        runner = RetryingOrchestrator(
            repository=repository,
            artifact_store=artifacts,
            context_builder=FileRunContextBuilder(repository_root),
            agent_adapter=adapter,
            agent_definitions=_definitions(),
            identities=AttemptIdentityFactory(),
            clock=_clock,
        )
        result = runner.run_task(task.id)
        assert result.task.status is TaskStatus.DONE
        assert result.task.attempts == 2
        assert adapter.requests[0].role is AgentRole.CODER
        assert adapter.requests[0].attempt == 2


def test_coder_without_plan_progress_stops_before_spending_the_remaining_budget(
    tmp_path: Path,
) -> None:
    from ai_software_engineer.orchestration.retry import (
        CODER_STALL_REASON,
        CODER_STALL_RUNS,
        RetryClassification,
    )

    # Every scripted checkpoint reports the same completed steps: the Coder is stuck.
    adapter = ScriptedAdapter(coder_progress=tuple(range(1, 9)))
    task, repository, runner = _runner(tmp_path, adapter, max_attempts=8)
    try:
        result = runner.run_task(task.id)

        assert isinstance(result, BlockedResult)
        assert result.classification is RetryClassification.BUDGET_EXHAUSTED
        assert result.reason == CODER_STALL_REASON
        coder_runs = [item for item in adapter.requests if item.role is AgentRole.CODER]
        # One checkpoint that progressed, then CODER_STALL_RUNS runs without progress.
        assert len(coder_runs) == CODER_STALL_RUNS + 1
        assert result.task.attempts < 8
        assert not result.task.work_budget_exhausted
    finally:
        repository.close()


def test_coder_progress_stall_needs_consecutive_identical_checkpoints() -> None:
    from ai_software_engineer.orchestration.retry import coder_progress_stalled

    template = make_coder_progress_artifact()

    def progress(sequence: int, completed: tuple[str, ...]) -> CoderProgressArtifact:
        return template.model_copy(
            update={
                "artifact_id": f"art_progress_{sequence:03d}",
                "content": template.content.model_copy(
                    update={"checkpoint_sequence": sequence, "completed_step_ids": completed}
                ),
            }
        )

    same = tuple(progress(item, ("step_a",)) for item in (1, 2, 3, 4))
    assert coder_progress_stalled(same)
    assert not coder_progress_stalled(same[1:])
    assert not coder_progress_stalled((*same[:3], progress(4, ("step_a", "step_b"))))
    assert not coder_progress_stalled((same[0], same[1], same[2], progress(5, ("step_a",))))
    assert not coder_progress_stalled(same, frozenset({"art_progress_002"}))
    # A human scope grant at checkpoint 3 restarts the window from that checkpoint.
    assert not coder_progress_stalled(same, floor=3)
    longer = (*same, progress(5, ("step_a",)), progress(6, ("step_a",)))
    assert coder_progress_stalled(longer, floor=3)


class CrashAfterQaRejectionOrchestrator(RetryingOrchestrator):
    """Stop right after a durable QA rejection routed a superseding candidate back."""

    def _transition(self, *args: object, **kwargs: object) -> tuple[Task, str]:
        task, event_id = super()._transition(*args, **kwargs)  # type: ignore[arg-type]
        if kwargs.get("reason") == "qa_failed_route_to_coder" and kwargs.get("attempt") == 3:
            raise RuntimeError("simulated stop after the second QA rejection")
        return task, event_id


def test_restart_after_rejecting_a_superseding_candidate_runs_the_coder_again(
    tmp_path: Path,
) -> None:
    repository_root = tmp_path / "project"
    repository_root.mkdir()
    task = _task(repository_root)
    artifacts = FileArtifactStore(tmp_path / "artifacts")
    with SqliteTaskRepository(tmp_path / "state.sqlite3") as repository:
        repository.create(task)
        first = CrashAfterQaRejectionOrchestrator(
            repository=repository,
            artifact_store=artifacts,
            context_builder=FileRunContextBuilder(repository_root),
            agent_adapter=ScriptedAdapter(qa_failures=(1, 2)),
            agent_definitions=_definitions(),
            identities=AttemptIdentityFactory(),
            clock=_clock,
        )
        with pytest.raises(RuntimeError, match="second QA rejection"):
            first.run_task(task.id)
        rejected = repository.list_events(task.id)[-1]
        assert rejected.reason == "qa_failed_route_to_coder"
        assert rejected.source_revision == "c" * 40

        adapter = ScriptedAdapter()
        result = RetryingOrchestrator(
            repository=repository,
            artifact_store=artifacts,
            context_builder=FileRunContextBuilder(repository_root),
            agent_adapter=adapter,
            agent_definitions=_definitions(),
            identities=AttemptIdentityFactory(),
            clock=_clock,
        ).run_task(task.id)

        # The rejected superseding candidate is not "recovered" straight back into QA.
        assert adapter.requests[0].role is AgentRole.CODER
        assert adapter.requests[0].attempt == 3
        assert "candidate_recovered" not in {
            event.reason for event in repository.list_events(task.id)
        }
        del result


def test_stalled_coder_with_engineering_policy_waits_at_its_open_checkpoint(
    tmp_path: Path,
) -> None:
    from ai_software_engineer.domain.engineering_authority import (
        EngineeringPolicy,
        EngineeringScope,
        LocalOperatorPrincipal,
    )
    from ai_software_engineer.orchestration.retry import CODER_STALL_RUNS

    class Waiting(Exception):
        pass

    calls: list[tuple[TaskStatus, str, str, tuple[str, ...]]] = []

    class Control:
        def wait(
            self,
            task: Task,
            *,
            classification: str,
            reason: str,
            source_revision: str,
            artifact_ids: tuple[str, ...],
        ) -> None:
            del reason
            calls.append((task.status, classification, source_revision, artifact_ids))
            raise Waiting()

    repository_root = tmp_path / "project"
    repository_root.mkdir()
    task = _task(repository_root).model_copy(
        update={
            "max_attempts": 8,
            "engineering_policy": EngineeringPolicy.bounded_local(
                scope=EngineeringScope(
                    team_id="team_stall",
                    project_id="project_stall",
                    repository_id="repository_stall",
                    repository_root=str(repository_root),
                ),
                principal=LocalOperatorPrincipal.trusted_local(),
            ),
        }
    )
    task = task.model_copy(
        update={
            "constraints": task.constraints.model_copy(update={"max_attempts": 8})
            if task.constraints is not None
            else None
        }
    )
    adapter = ScriptedAdapter(coder_progress=tuple(range(1, 9)))
    with SqliteTaskRepository(tmp_path / "state.sqlite3") as repository:
        repository.create(task)
        runner = RetryingOrchestrator(
            repository=repository,
            artifact_store=FileArtifactStore(tmp_path / "artifacts"),
            context_builder=FileRunContextBuilder(repository_root),
            agent_adapter=adapter,
            agent_definitions=_definitions(),
            identities=AttemptIdentityFactory(),
            clock=_clock,
            delivery_failure_control=Control(),
        )
        with pytest.raises(Waiting):
            runner.run_task(task.id)
        current = repository.get(task.id)
        # The Coder checkpoint stays open for an engineering decision (e.g. a baseline
        # rebind); it is not turned into a terminal BLOCKED Task.
        assert current.status is TaskStatus.CONTINUE_REQUIRED
        assert all(
            event.to_status is not TaskStatus.BLOCKED for event in repository.list_events(task.id)
        )
        ((status, classification, _source, evidence),) = calls
        assert status is TaskStatus.CONTINUE_REQUIRED
        assert classification == "ENGINEERING_AUTHORIZATION"
        assert len(evidence) == 1 and evidence[0].startswith("art_progress_")
        coder_runs = [item for item in adapter.requests if item.role is AgentRole.CODER]
        assert len(coder_runs) == CODER_STALL_RUNS + 1

        # An approved scope grant at the stalled checkpoint restarts the stall window:
        # the same Task resumes from CONTINUE_REQUIRED instead of waiting again at once.
        stalled_checkpoint = len(coder_runs)
        resumed = RetryingOrchestrator(
            repository=repository,
            artifact_store=FileArtifactStore(tmp_path / "artifacts"),
            context_builder=FileRunContextBuilder(repository_root),
            agent_adapter=adapter,
            agent_definitions=_definitions(),
            identities=AttemptIdentityFactory(),
            clock=_clock,
            delivery_failure_control=Control(),
            coder_scope_floor=lambda _task: stalled_checkpoint,
        )
        with pytest.raises(Waiting):
            resumed.run_task(task.id)
        coder_runs = [item for item in adapter.requests if item.role is AgentRole.CODER]
        assert len(coder_runs) == 2 * CODER_STALL_RUNS + 1
        assert len(calls) == 2


def test_quota_exhausted_role_waits_for_a_human_model_decision(tmp_path: Path) -> None:
    from ai_software_engineer.domain.engineering_authority import (
        EngineeringPolicy,
        EngineeringScope,
        LocalOperatorPrincipal,
    )
    from ai_software_engineer.domain.retry_policy import DeliveryRetryPolicy
    from ai_software_engineer.orchestration.retry import MODEL_QUOTA_EVIDENCE_PREFIX

    class Waiting(Exception):
        pass

    calls: list[tuple[str, tuple[str, ...]]] = []

    class Control:
        def wait(
            self,
            task: Task,
            *,
            classification: str,
            reason: str,
            source_revision: str,
            artifact_ids: tuple[str, ...],
        ) -> None:
            del task, reason, source_revision
            calls.append((classification, artifact_ids))
            raise Waiting()

    class QuotaQa(ScriptedAdapter):
        def run(self, request: AgentRequest) -> AgentResult:
            if request.role is AgentRole.QA:
                self.requests.append(request)
                return AgentResult(
                    run_id=request.run_id,
                    task_id=request.task_id,
                    role=request.role,
                    attempt=request.attempt,
                    source_revision=request.source_revision,
                    context_manifest_id=request.context_manifest_id,
                    status=AgentRunStatus.FAILED,
                    error=AgentFailure(
                        code=AgentErrorCode.QUOTA_EXHAUSTED,
                        message="quota exhausted",
                        transient=True,
                    ),
                )
            return super().run(request)

    repository_root = tmp_path / "project"
    repository_root.mkdir()
    task = _task(repository_root).model_copy(
        update={
            "engineering_policy": EngineeringPolicy.bounded_local(
                scope=EngineeringScope(
                    team_id="team_quota",
                    project_id="project_quota",
                    repository_id="repository_quota",
                    repository_root=str(repository_root),
                ),
                principal=LocalOperatorPrincipal.trusted_local(),
            ),
        }
    )
    policy = DeliveryRetryPolicy()
    assert task.constraints is not None
    task = task.model_copy(
        update={
            "retry_policy": policy,
            "max_attempts": policy.execution_limit,
            "constraints": task.constraints.model_copy(
                update={"max_attempts": policy.execution_limit}
            ),
        }
    )
    adapter = QuotaQa()
    with SqliteTaskRepository(tmp_path / "state.sqlite3") as repository:
        repository.create(task)
        runner = RetryingOrchestrator(
            repository=repository,
            artifact_store=FileArtifactStore(tmp_path / "artifacts"),
            context_builder=FileRunContextBuilder(repository_root),
            agent_adapter=adapter,
            agent_definitions=_definitions(),
            identities=AttemptIdentityFactory(),
            clock=_clock,
            delivery_failure_control=Control(),
        )
        with pytest.raises(Waiting):
            runner.run_task(task.id)
        qa_runs = [request for request in adapter.requests if request.role is AgentRole.QA]
        # One failed call, then a human decision: no silent retries of the same model.
        assert len(qa_runs) == 1
        ((classification, evidence),) = calls
        assert classification == "ENGINEERING_AUTHORIZATION"
        assert evidence == (MODEL_QUOTA_EVIDENCE_PREFIX + qa_runs[0].run_id,)
        current = repository.get(task.id)
        assert current.status is TaskStatus.QA
        # The next decision runs as a fresh attempt, never a replay of this failure.
        assert current.attempts == qa_runs[0].attempt + 1
