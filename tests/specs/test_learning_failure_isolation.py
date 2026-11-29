"""L8 failure isolation of the Learning collection chain.

Report acceptance -> L5 work item registration -> L6 batch proposal -> L7 automatic
entry. Every injected fault must leave acceptance, verdict, Task state, queue
publications and knowledge selection unchanged, must be visible only in the
collection records, and must be recoverable through an existing explicit path.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from jsonschema import Draft202012Validator

from ai_software_engineer.artifacts.ports import ArtifactRef
from ai_software_engineer.domain import Artifact
from ai_software_engineer.learning import ProjectLearningStore
from ai_software_engineer.learning_auto_collection import (
    AUTO_COLLECTION_LOCK_NAME,
    AutomaticLearningCollector,
    LearningAutoCollectionReason,
    LearningAutoCollectionResult,
    LearningAutoCollectionStatus,
)
from ai_software_engineer.learning_auto_collection import DETAIL_LIMIT as AUTO_DETAIL_LIMIT
from ai_software_engineer.learning_batch import DETAIL_LIMIT as BATCH_DETAIL_LIMIT
from ai_software_engineer.learning_batch import (
    LearningBatchFailureReason,
    LearningBatchStore,
    LearningWorkItemStatus,
    retry_failed_learning_work_items,
)
from ai_software_engineer.learning_work_items import (
    LearningCollectionWorkItem,
    LearningRegistrationFailure,
    LearningRegistrationReason,
    LearningWorkItemRegistrar,
    LearningWorkItemStore,
    WorkItemPutOutcome,
    reconcile_learning_work_items,
)
from ai_software_engineer.project_workspace import ProjectWorkspace
from ai_software_engineer.store.repository import SqliteTaskRepository
from ai_software_engineer.work_queue.execution_store import MySqlRoleQueue
from ai_software_engineer.work_queue.worker import AcceptedArtifactStore, WorkerExecutionGuard
from tests.domain.factories import make_state_event, make_task
from tests.specs.test_learning_auto_collection import (
    NOW,
    Env,
    _collector,
    _env,
    _proposal_dirs,
    _report,
)
from tests.specs.test_learning_work_items import FakeGuard, FakeLease, FakeQueue

SCHEMAS = Path(__file__).resolve().parents[2] / "schemas"
REGISTRATION_DETAIL_LIMIT = 512
NOISE = "x" * 4000
TASK_ID = make_task().id

AcceptanceFacts = tuple[object, ...]


class SimulatedCrash(BaseException):
    """Process interruption between two steps; deliberately not an Exception."""


class InjectedItemStore(LearningWorkItemStore):
    """Work item writes fail; registration-failure writes still work."""

    def __init__(self, root: Path, secret: str) -> None:
        super().__init__(root)
        self.secret = secret

    def put_item(self, item: LearningCollectionWorkItem) -> WorkItemPutOutcome:
        raise OSError(f"disk unavailable token={self.secret} {NOISE}")


class ExplodingCollector(AutomaticLearningCollector):
    secret = ""

    def trigger(self) -> LearningAutoCollectionResult:
        raise RuntimeError(f"collector exploded token={self.secret} {NOISE}")


def _crash(self: object, *args: object, **kwargs: object) -> object:
    raise SimulatedCrash("process interrupted between steps")


def _failing_propose(secret: str) -> object:
    def fail(self: ProjectLearningStore, event: object, **kwargs: object) -> object:
        raise OSError(f"proposal store unavailable token={secret} {NOISE}")

    return fail


@pytest.fixture
def tasks(tmp_path: Path) -> Iterator[SqliteTaskRepository]:
    repository = SqliteTaskRepository(tmp_path / "tasks" / "state.db")
    repository.create(make_task())
    repository.append_event(make_state_event())
    assert repository.current_revision(TASK_ID) == 1
    yield repository
    repository.close()


def _task_facts(repository: SqliteTaskRepository) -> tuple[object, ...]:
    return (
        repository.get(TASK_ID).to_wire(),
        tuple(event.to_wire() for event in repository.list_events(TASK_ID)),
        repository.current_revision(TASK_ID),
    )


def _registrar(
    env: Env, report: Artifact, store: LearningWorkItemStore | None = None
) -> LearningWorkItemRegistrar:
    return LearningWorkItemRegistrar(env.store_root, env.ownership(report.task_id), store=store)


def _acceptance(
    env: Env,
    queue: FakeQueue,
    report: Artifact,
    *,
    registrar: LearningWorkItemRegistrar | None,
    collector: AutomaticLearningCollector | None,
) -> AcceptedArtifactStore:
    return AcceptedArtifactStore(
        env.artifacts,
        cast(MySqlRoleQueue, queue),
        report.task_id,
        cast(WorkerExecutionGuard, FakeGuard(FakeLease(queue))),
        learning_registrar=registrar,
        learning_collector=collector,
    )


def _ref_facts(env: Env, ref: ArtifactRef) -> tuple[object, ...]:
    return (
        ref.artifact_id,
        ref.task_id,
        ref.kind,
        ref.sha256,
        ref.path.relative_to(env.artifacts_root),
    )


def _queue_facts(queue: FakeQueue) -> tuple[object, ...]:
    return tuple(
        (
            p.receipt,
            p.checkpoint_sequence,
            p.run_id,
            p.source_revision,
            p.work_item_id,
            p.lease_id,
        )
        for p in queue.publications
    )


def _report_facts(env: Env, report: Artifact) -> tuple[object, ...]:
    path = env.artifacts_root / f"{report.artifact_id}.json"
    stored = env.artifacts.get(report.artifact_id)
    content = stored.content.model_dump(mode="json")
    assert stored.integrity.sha256 == report.integrity.sha256
    assert content == report.content.model_dump(mode="json")
    return (
        hashlib.sha256(path.read_bytes()).hexdigest(),
        stored.integrity.sha256,
        content.get("status"),
    )


def _baseline(tmp_path: Path, *observation_ids: str) -> AcceptanceFacts:
    """Fault-free acceptance facts of the same report in an independent workspace."""
    env = _env(tmp_path / "baseline")
    report = _report(env, *observation_ids)
    queue = FakeQueue()
    ref = _acceptance(
        env, queue, report, registrar=_registrar(env, report), collector=_collector(env)
    ).put(report)
    return (_ref_facts(env, ref), _queue_facts(queue), _report_facts(env, report))


def _selections(env: Env) -> tuple[bytes | None, ...]:
    paths = (
        env.team_root / "knowledge" / "selection.json",
        env.project.root / "knowledge" / "selection.json",
    )
    return tuple(path.read_bytes() if path.exists() else None for path in paths)


def _assert_unpublished(env: Env, selections: tuple[bytes | None, ...]) -> None:
    assert _selections(env) == selections
    for directory in _proposal_dirs(env):
        assert sorted(p.name for p in directory.iterdir()) == ["proposal.json"]
    for view in ProjectLearningStore(env.project).list():
        assert view.authorization is None and view.decision is None


def _work_items(env: Env) -> list[str]:
    if not env.store_root.exists():
        return []
    store = LearningWorkItemStore(env.store_root, read_only=True)
    return sorted(item.work_item_id for item in store.list_items())


def _status(env: Env, work_item_id: str) -> LearningWorkItemStatus:
    return LearningBatchStore(env.store_root, read_only=True).status(work_item_id)


def _proposal_tree(env: Env) -> dict[str, bytes]:
    return {f"{d.name}/{p.name}": p.read_bytes() for d in _proposal_dirs(env) for p in d.iterdir()}


def _assert_recovered(env: Env, expected_items: int) -> None:
    items = _work_items(env)
    assert len(items) == expected_items
    batch = LearningBatchStore(env.store_root, read_only=True)
    proposal_ids: set[str] = set()
    for work_item_id in items:
        assert batch.status(work_item_id) is LearningWorkItemStatus.PROCESSED
        outcome = batch.find_outcome(work_item_id)
        assert outcome is not None
        proposal_ids.add(outcome.proposal_id)
    assert {d.name for d in _proposal_dirs(env)} == proposal_ids
    views = ProjectLearningStore(env.project).list()
    assert {view.proposal.proposal_id for view in views} == proposal_ids


def _assert_secret_absent(root: Path, secret: str) -> None:
    needle = secret.encode()
    for path in root.rglob("*"):
        if path.is_file():
            assert needle not in path.read_bytes(), path


def _validator(name: str) -> Draft202012Validator:
    return Draft202012Validator(json.loads((SCHEMAS / name).read_text(encoding="utf-8")))


def _tree(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _changed(before: dict[str, str], after: dict[str, str]) -> set[str]:
    return {k for k in after if before.get(k) != after[k]} | {k for k in before if k not in after}


def test_registration_write_failure_is_isolated_and_reconciled(
    tmp_path: Path, tasks: SqliteTaskRepository
) -> None:
    expected = _baseline(tmp_path, "obs_reg")
    env = _env(tmp_path / "failing")
    report = _report(env, "obs_reg")
    queue = FakeQueue()
    task_before, selections = _task_facts(tasks), _selections(env)
    secret = secrets.token_hex(24)

    failing = _registrar(env, report, InjectedItemStore(env.store_root, secret))
    ref = _acceptance(env, queue, report, registrar=failing, collector=_collector(env)).put(report)

    assert (_ref_facts(env, ref), _queue_facts(queue), _report_facts(env, report)) == expected
    assert _task_facts(tasks) == task_before
    _assert_unpublished(env, selections)
    assert _proposal_dirs(env) == []
    store = LearningWorkItemStore(env.store_root, read_only=True)
    assert store.list_items() == ()
    (failure,) = store.list_failures()
    assert failure.reason_code is LearningRegistrationReason.STORE_ERROR
    assert failure.observation_id == "obs_reg"
    assert failure.artifact_id == report.artifact_id
    assert failure.artifact_sha256 == report.integrity.sha256
    assert failure.detail.startswith("OSError")
    assert secret not in failure.detail
    assert len(failure.detail) <= REGISTRATION_DETAIL_LIMIT
    assert _collector(env).list_failures() == ()
    _assert_secret_absent(tmp_path, secret)

    reconciled = reconcile_learning_work_items(
        LearningWorkItemStore(env.store_root),
        ownership=env.ownership(report.task_id),
        queue=queue,
        artifacts=env.artifacts,
    )
    assert reconciled.skipped == ()
    (work_item_id,) = reconciled.registered
    assert _status(env, work_item_id) is LearningWorkItemStatus.PENDING
    resumed = _collector(env).trigger()

    assert resumed.status is LearningAutoCollectionStatus.PROCESSED
    assert resumed.processed_count == 1 and resumed.failed_count == 0
    _assert_recovered(env, 1)
    assert (_ref_facts(env, ref), _queue_facts(queue), _report_facts(env, report)) == expected
    assert _task_facts(tasks) == task_before
    _assert_unpublished(env, selections)


def test_batch_source_read_failure_is_isolated_and_retried(
    tmp_path: Path, tasks: SqliteTaskRepository
) -> None:
    expected = _baseline(tmp_path, "obs_source")
    env = _env(tmp_path / "failing")
    report = _report(env, "obs_source")
    queue = FakeQueue()
    task_before, selections = _task_facts(tasks), _selections(env)
    ref = _acceptance(env, queue, report, registrar=_registrar(env, report), collector=None).put(
        report
    )
    (work_item_id,) = _work_items(env)
    path = env.artifacts_root / f"{report.artifact_id}.json"
    saved = path.read_bytes()
    path.unlink()

    failed = _collector(env).trigger()

    assert failed.status is LearningAutoCollectionStatus.PROCESSED
    assert failed.processed_count == 0 and failed.failed_count == 1
    assert _status(env, work_item_id) is LearningWorkItemStatus.FAILED
    (failure,) = LearningBatchStore(env.store_root, read_only=True).failures(work_item_id)
    assert failure.reason_code is LearningBatchFailureReason.SOURCE_MISSING
    assert failure.attempt == 1 and len(failure.detail) <= BATCH_DETAIL_LIMIT
    _validator("learning-batch-failure.schema.json").validate(failure.to_wire())
    assert _collector(env).list_failures() == ()
    assert _proposal_dirs(env) == []
    path.write_bytes(saved)
    assert (_ref_facts(env, ref), _queue_facts(queue), _report_facts(env, report)) == expected
    assert _task_facts(tasks) == task_before
    _assert_unpublished(env, selections)

    # The automatic entry never retries a FAILED item.
    replay = _collector(env).trigger()
    assert replay.processed_count == 0 and replay.failed_count == 0
    assert _status(env, work_item_id) is LearningWorkItemStatus.FAILED

    retried = retry_failed_learning_work_items(
        env.project,
        repository_id=env.repository_id,
        store_root=env.store_root,
        work_item_ids=[work_item_id],
        clock=lambda: NOW,
    )

    assert len(retried.processed) == 1 and retried.failed == () and retried.rejected == ()
    _assert_recovered(env, 1)
    assert (_ref_facts(env, ref), _queue_facts(queue), _report_facts(env, report)) == expected
    assert _task_facts(tasks) == task_before
    _assert_unpublished(env, selections)


def test_proposal_write_failure_is_isolated_and_retried(
    tmp_path: Path, tasks: SqliteTaskRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = _baseline(tmp_path, "obs_proposal")
    env = _env(tmp_path / "failing")
    report = _report(env, "obs_proposal")
    queue = FakeQueue()
    task_before, selections = _task_facts(tasks), _selections(env)
    secret = secrets.token_hex(24)
    monkeypatch.setattr(ProjectLearningStore, "propose_observation_event", _failing_propose(secret))

    ref = _acceptance(
        env, queue, report, registrar=_registrar(env, report), collector=_collector(env)
    ).put(report)
    monkeypatch.undo()

    assert (_ref_facts(env, ref), _queue_facts(queue), _report_facts(env, report)) == expected
    assert _task_facts(tasks) == task_before
    (work_item_id,) = _work_items(env)
    assert _status(env, work_item_id) is LearningWorkItemStatus.FAILED
    (failure,) = LearningBatchStore(env.store_root, read_only=True).failures(work_item_id)
    assert failure.reason_code is LearningBatchFailureReason.STORE_ERROR
    assert failure.detail.startswith("OSError")
    assert secret not in failure.detail and len(failure.detail) <= BATCH_DETAIL_LIMIT
    _validator("learning-batch-failure.schema.json").validate(failure.to_wire())
    assert _proposal_dirs(env) == []
    _assert_unpublished(env, selections)
    _assert_secret_absent(tmp_path, secret)

    replay = _collector(env).trigger()
    assert replay.processed_count == 0 and replay.failed_count == 0
    assert _status(env, work_item_id) is LearningWorkItemStatus.FAILED

    retried = retry_failed_learning_work_items(
        env.project,
        repository_id=env.repository_id,
        store_root=env.store_root,
        work_item_ids=[work_item_id],
        clock=lambda: NOW,
    )

    assert len(retried.processed) == 1 and retried.failed == ()
    _assert_recovered(env, 1)
    assert (_ref_facts(env, ref), _queue_facts(queue), _report_facts(env, report)) == expected
    assert _task_facts(tasks) == task_before
    _assert_unpublished(env, selections)


@pytest.mark.parametrize("injection", ("process_batch", "open_project", "trigger"))
def test_automatic_entry_exception_is_isolated_and_recovered(
    tmp_path: Path, tasks: SqliteTaskRepository, injection: str
) -> None:
    expected = _baseline(tmp_path, "obs_auto")
    env = _env(tmp_path / "failing")
    report = _report(env, "obs_auto")
    queue = FakeQueue()
    task_before, selections = _task_facts(tasks), _selections(env)
    secret = secrets.token_hex(24)
    reason: LearningAutoCollectionReason | None
    collector: AutomaticLearningCollector
    if injection == "process_batch":

        def boom(project: ProjectWorkspace, **kwargs: object) -> object:
            raise RuntimeError(f"batch exploded token={secret} {NOISE}")

        collector = _collector(env, process_batch=boom)
        reason = LearningAutoCollectionReason.UNEXPECTED_ERROR
    elif injection == "open_project":

        def unavailable() -> ProjectWorkspace:
            raise OSError(f"project unavailable token={secret} {NOISE}")

        collector = AutomaticLearningCollector(
            env.store_root, env.repository_id, unavailable, clock=lambda: NOW
        )
        reason = LearningAutoCollectionReason.PROJECT_UNAVAILABLE
    else:
        exploding = ExplodingCollector(env.store_root, env.repository_id, lambda: env.project)
        exploding.secret = secret
        collector = exploding
        reason = None

    ref = _acceptance(
        env, queue, report, registrar=_registrar(env, report), collector=collector
    ).put(report)

    assert (_ref_facts(env, ref), _queue_facts(queue), _report_facts(env, report)) == expected
    assert _task_facts(tasks) == task_before
    failures = _collector(env).list_failures()
    if reason is None:
        assert failures == ()
    else:
        (failure,) = failures
        assert failure.reason_code is reason and failure.batch_error_code is None
        assert failure.repository_id == env.repository_id
        assert secret not in failure.detail and len(failure.detail) <= AUTO_DETAIL_LIMIT
        _validator("learning-auto-collection-failure.schema.json").validate(failure.to_wire())
    (work_item_id,) = _work_items(env)
    assert _status(env, work_item_id) is LearningWorkItemStatus.PENDING
    assert LearningBatchStore(env.store_root, read_only=True).failures(work_item_id) == ()
    assert _proposal_dirs(env) == []
    _assert_unpublished(env, selections)
    _assert_secret_absent(tmp_path, secret)

    explicit_id: str | None = None
    if injection == "open_project":
        (view,) = ProjectLearningStore(env.project).collect(collected_at=NOW)
        assert view.authorization is None and view.decision is None
        explicit_id = view.proposal.proposal_id
    resumed = _collector(env).trigger()

    assert resumed.status is LearningAutoCollectionStatus.PROCESSED
    assert resumed.processed_count == 1 and resumed.failed_count == 0
    _assert_recovered(env, 1)
    if explicit_id is not None:
        outcome = LearningBatchStore(env.store_root, read_only=True).find_outcome(work_item_id)
        assert outcome is not None and outcome.proposal_id == explicit_id
    assert (_ref_facts(env, ref), _queue_facts(queue), _report_facts(env, report)) == expected
    assert _task_facts(tasks) == task_before
    _assert_unpublished(env, selections)


@pytest.mark.parametrize(
    "point", ("after_acceptance", "after_registration", "after_proposal", "after_outcome")
)
def test_interruption_between_steps_is_resumable(
    tmp_path: Path, tasks: SqliteTaskRepository, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    expected = _baseline(tmp_path, "obs_crash")
    env = _env(tmp_path / "failing")
    report = _report(env, "obs_crash")
    queue = FakeQueue()
    task_before, selections = _task_facts(tasks), _selections(env)
    registrar = None if point == "after_acceptance" else _registrar(env, report)
    collector = None if point in ("after_acceptance", "after_registration") else _collector(env)
    if point == "after_proposal":
        monkeypatch.setattr(LearningBatchStore, "put_outcome", _crash)
    elif point == "after_outcome":
        monkeypatch.setattr(LearningBatchStore, "put_cursor", _crash)
    accepted = _acceptance(env, queue, report, registrar=registrar, collector=collector)

    if collector is None:
        ref = accepted.put(report)
        assert _ref_facts(env, ref) == expected[0]
    else:
        # The acceptance commit precedes the crash; the process then terminates.
        with pytest.raises(SimulatedCrash):
            accepted.put(report)
    assert (_queue_facts(queue), _report_facts(env, report)) == expected[1:]
    assert _task_facts(tasks) == task_before
    # Discard every in-process object; only durable files survive the crash.
    del accepted, registrar, collector
    monkeypatch.undo()

    if point == "after_acceptance":
        assert _work_items(env) == []
        reconciled = reconcile_learning_work_items(
            LearningWorkItemStore(env.store_root),
            ownership=env.ownership(report.task_id),
            queue=queue,
            artifacts=env.artifacts,
        )
        assert len(reconciled.registered) == 1 and reconciled.skipped == ()
    (work_item_id,) = _work_items(env)
    batch = LearningBatchStore(env.store_root, read_only=True)
    outcome_before: bytes | None = None
    if point in ("after_acceptance", "after_registration"):
        assert batch.status(work_item_id) is LearningWorkItemStatus.PENDING
        assert _proposal_dirs(env) == []
    elif point == "after_proposal":
        assert batch.status(work_item_id) is LearningWorkItemStatus.PENDING
        assert batch.failures(work_item_id) == ()
        assert len(_proposal_dirs(env)) == 1
    else:
        assert batch.status(work_item_id) is LearningWorkItemStatus.PROCESSED
        assert list(env.store_root.glob("batch-cursors-*.json")) == []
        (outcome_file,) = env.store_root.glob("batch-outcomes-*.json")
        outcome_before = outcome_file.read_bytes()
        assert len(_proposal_dirs(env)) == 1
    proposals_before = _proposal_tree(env)
    _assert_unpublished(env, selections)

    resumed = AutomaticLearningCollector(
        env.store_root, env.repository_id, lambda: env.project, clock=lambda: NOW
    ).trigger()

    assert resumed.status is LearningAutoCollectionStatus.PROCESSED
    assert resumed.failed_count == 0
    assert resumed.processed_count == (0 if point == "after_outcome" else 1)
    _assert_recovered(env, 1)
    if point in ("after_proposal", "after_outcome"):
        assert _proposal_tree(env) == proposals_before
    if outcome_before is not None:
        (outcome_file,) = env.store_root.glob("batch-outcomes-*.json")
        assert outcome_file.read_bytes() == outcome_before
    assert (_queue_facts(queue), _report_facts(env, report)) == expected[1:]
    assert _task_facts(tasks) == task_before
    _assert_unpublished(env, selections)


def test_failure_records_are_redacted_bounded_and_confined(
    tmp_path: Path, tasks: SqliteTaskRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path / "failing")
    root = (tmp_path / "failing" / "platform").resolve()
    code = tmp_path / "failing" / "code"
    queue = FakeQueue()
    task_before, selections = _task_facts(tasks), _selections(env)
    secret = secrets.token_hex(24)
    before = _tree(root)

    registration_report = _report(env, "obs_sum_reg")
    _acceptance(
        env,
        queue,
        registration_report,
        registrar=_registrar(env, registration_report, InjectedItemStore(env.store_root, secret)),
        collector=None,
    ).put(registration_report)
    batch_report = _report(env, "obs_sum_batch")
    with monkeypatch.context() as patch:
        patch.setattr(ProjectLearningStore, "propose_observation_event", _failing_propose(secret))
        _acceptance(
            env,
            queue,
            batch_report,
            registrar=_registrar(env, batch_report),
            collector=_collector(env),
        ).put(batch_report)
    (batch_item,) = _work_items(env)
    auto_report = _report(env, "obs_sum_auto")

    def boom(project: ProjectWorkspace, **kwargs: object) -> object:
        raise RuntimeError(f"provider failed token={secret} {NOISE}")

    auto = _collector(env, process_batch=boom)
    _acceptance(
        env, queue, auto_report, registrar=_registrar(env, auto_report), collector=auto
    ).put(auto_report)
    (auto_item,) = set(_work_items(env)) - {batch_item}

    registration_failures = LearningWorkItemStore(env.store_root, read_only=True).list_failures()
    (registration,) = registration_failures
    assert registration.reason_code is LearningRegistrationReason.STORE_ERROR
    assert registration.artifact_id == registration_report.artifact_id
    assert LearningRegistrationFailure.model_validate(registration.to_wire()) == registration
    assert len(registration.detail) <= REGISTRATION_DETAIL_LIMIT
    (batch_failure,) = LearningBatchStore(env.store_root, read_only=True).failures(batch_item)
    assert batch_failure.reason_code is LearningBatchFailureReason.STORE_ERROR
    assert len(batch_failure.detail) <= BATCH_DETAIL_LIMIT
    _validator("learning-batch-failure.schema.json").validate(batch_failure.to_wire())
    (auto_failure,) = auto.list_failures()
    assert auto_failure.reason_code is LearningAutoCollectionReason.UNEXPECTED_ERROR
    assert len(auto_failure.detail) <= AUTO_DETAIL_LIMIT
    _validator("learning-auto-collection-failure.schema.json").validate(auto_failure.to_wire())
    for detail in (registration.detail, batch_failure.detail, auto_failure.detail):
        assert secret not in detail
    assert _status(env, batch_item) is LearningWorkItemStatus.FAILED
    assert _status(env, auto_item) is LearningWorkItemStatus.PENDING
    _assert_secret_absent(tmp_path, secret)

    store_prefix = env.store_root.resolve().relative_to(root).as_posix()
    lock = (env.store_root.parent / AUTO_COLLECTION_LOCK_NAME).resolve().relative_to(root)
    accepted_files = {
        (env.artifacts_root / f"{r.artifact_id}.json").resolve().relative_to(root).as_posix()
        for r in (registration_report, batch_report, auto_report)
    }

    def confined(path: str, *, proposals: bool) -> bool:
        if path.startswith(store_prefix + "/") or path == lock.as_posix():
            return True
        if path in accepted_files:
            return True
        prefix = env.proposals_root.resolve().relative_to(root).as_posix() + "/"
        return proposals and path.startswith(prefix) and path.endswith("/proposal.json")

    changed = _changed(before, _tree(root))
    assert changed and all(confined(path, proposals=False) for path in changed), changed
    assert not [p for p in code.rglob("*") if p.is_file()]
    assert _task_facts(tasks) == task_before
    _assert_unpublished(env, selections)

    reconcile_learning_work_items(
        LearningWorkItemStore(env.store_root),
        ownership=env.ownership(registration_report.task_id),
        queue=queue,
        artifacts=env.artifacts,
    )
    retry_failed_learning_work_items(
        env.project,
        repository_id=env.repository_id,
        store_root=env.store_root,
        work_item_ids=[batch_item],
        clock=lambda: NOW,
    )
    assert _collector(env).trigger().processed_count == 2

    _assert_recovered(env, 3)
    changed = _changed(before, _tree(root))
    assert all(confined(path, proposals=True) for path in changed), changed
    assert not [p for p in code.rglob("*") if p.is_file()]
    assert _task_facts(tasks) == task_before
    _assert_unpublished(env, selections)
    _assert_secret_absent(tmp_path, secret)
