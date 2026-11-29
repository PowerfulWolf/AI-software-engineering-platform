"""L9 automatic Learning collection switch and bounded historical backfill.

The switch only gates the acceptance-time wiring (registrar and collector
factories). Explicit ``collect``/``reconcile``/``retry`` and the backfill function
never read it. Fixtures reuse the L5/L7 fakes without modifying those files.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, cast

import pytest

from ai_software_engineer.artifacts.ports import ArtifactRef
from ai_software_engineer.domain import Artifact
from ai_software_engineer.domain.retry_policy import ExecutionRetryPolicy
from ai_software_engineer.learning import ProjectLearningStore
from ai_software_engineer.learning_auto_collection import (
    AutomaticLearningCollector,
    LearningAutoCollectionResult,
    LearningAutoCollectionStatus,
    optional_learning_collector,
)
from ai_software_engineer.learning_backfill import (
    DEFAULT_BACKFILL_LIMIT,
    MAX_BACKFILL_LIMIT,
    LearningBackfillResult,
    LearningBackfillSkipReason,
    backfill_learning_work_items,
    list_learning_backfill_audits,
)
from ai_software_engineer.learning_batch import (
    LearningBatchStore,
    LearningWorkItemStatus,
    process_learning_work_item_batch,
    retry_failed_learning_work_items,
)
from ai_software_engineer.learning_events import LearningCollectionEvent
from ai_software_engineer.learning_work_items import (
    LearningWorkItemRegistrar,
    LearningWorkItemStore,
    optional_learning_registrar,
    reconcile_learning_work_items,
)
from ai_software_engineer.project_workspace import ProjectWorkspace
from ai_software_engineer.team_workspace import TeamWorkspace
from ai_software_engineer.work_queue.execution_store import AcceptedRoleArtifact, MySqlRoleQueue
from ai_software_engineer.work_queue.worker import AcceptedArtifactStore, WorkerExecutionGuard
from tests.domain.factories import make_implementation_artifact
from tests.specs.test_learning_auto_collection import (
    NOW,
    Env,
    _collector,
    _env,
    _proposal_dirs,
    _report,
)
from tests.specs.test_learning_work_items import FakeGuard, FakeLease, FakeQueue

DISABLED = ExecutionRetryPolicy(automatic_learning_collection=False)
ENABLED = ExecutionRetryPolicy()


def _forbidden_team() -> TeamWorkspace:
    raise AssertionError("a disabled factory must not open the Team")


def _scope(env: Env, task_id: str) -> dict[str, str]:
    return {
        "team_id": env.project.manifest.team_id,
        "project_id": env.project.manifest.project_id,
        "repository_id": env.repository_id,
        "task_id": task_id,
    }


def _accept(
    env: Env, queue: FakeQueue, report: Artifact, policy: ExecutionRetryPolicy
) -> ArtifactRef:
    """Accept one report through the factories wired exactly like production."""
    enabled = policy.automatic_learning_collection
    registrar = optional_learning_registrar(
        env.store_root, **_scope(env, report.task_id), enabled=enabled
    )
    collector: AutomaticLearningCollector | None
    if enabled:
        collector = _collector(env)
    else:
        collector = optional_learning_collector(
            env.store_root,
            open_team=_forbidden_team,
            **_scope(env, report.task_id),
            enabled=False,
        )
        assert registrar is None and collector is None
    return AcceptedArtifactStore(
        env.artifacts,
        cast(MySqlRoleQueue, queue),
        report.task_id,
        cast(WorkerExecutionGuard, FakeGuard(FakeLease(queue))),
        learning_registrar=registrar,
        learning_collector=collector,
    ).put(report)


def _tree(root: Path) -> dict[str, str]:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _items(env: Env) -> list[str]:
    if not env.store_root.exists():
        return []
    store = LearningWorkItemStore(env.store_root, read_only=True)
    return sorted(item.work_item_id for item in store.list_items())


def _event_id(env: Env, report: Artifact, observation_id: str) -> str:
    event = LearningCollectionEvent.create(
        **{k: v for k, v in _scope(env, report.task_id).items() if k != "task_id"},
        task_id=report.task_id,
        run_id=report.producer.run_id,
        role=report.producer.role.value,
        artifact_id=report.artifact_id,
        artifact_sha256=report.integrity.sha256,
        source_revision=report.source_revision,
        observation_id=observation_id,
    )
    return str(event.event_id)


def _ref_facts(env: Env, ref: ArtifactRef) -> tuple[object, ...]:
    return (
        ref.artifact_id,
        ref.task_id,
        ref.kind,
        ref.sha256,
        ref.path.relative_to(env.artifacts_root),
    )


def _historical(env: Env, queue: FakeQueue, report: Artifact) -> None:
    """An accepted historical report that was never registered."""
    env.artifacts.put(report)
    queue.publish(report)


def _backfill(env: Env, queue: FakeQueue, **kwargs: Any) -> LearningBackfillResult:
    task_ids = cast(list[str], kwargs.pop("task_ids", [env.reports[0].task_id]))
    return backfill_learning_work_items(
        LearningWorkItemStore(env.store_root),
        team_id=env.project.manifest.team_id,
        project_id=env.project.manifest.project_id,
        repository_id=env.repository_id,
        task_ids=task_ids,
        queue=queue,
        artifacts=env.artifacts,
        **kwargs,
    )


def _proposal_ids(env: Env) -> list[str]:
    return sorted(d.name for d in _proposal_dirs(env))


# --- ac_001 wiring: the switch value ------------------------------------------


def test_disabled_factories_return_none_without_io(tmp_path: Path) -> None:
    root = tmp_path / "absent" / "state" / "learning-collection"
    scope: dict[str, Any] = {
        "team_id": "team_fixture",
        "project_id": "project_fixture",
        "repository_id": "repository_fixture",
        "task_id": "task_fixture",
    }
    opened: list[object] = []

    def open_team() -> TeamWorkspace:
        opened.append(object())
        raise AssertionError("factories must not open the Team")

    assert DISABLED.automatic_learning_collection is False
    assert ENABLED.automatic_learning_collection is True
    assert optional_learning_registrar(root, **scope, enabled=False) is None
    assert optional_learning_collector(root, open_team=open_team, **scope, enabled=False) is None
    assert not (tmp_path / "absent").exists()
    assert opened == []

    # Default stays enabled and construction still performs no IO.
    registrar = optional_learning_registrar(root, **scope)
    collector = optional_learning_collector(root, open_team=open_team, **scope)
    assert registrar is not None and registrar.ownership.task_id == "task_fixture"
    assert collector is not None
    assert not (tmp_path / "absent").exists()
    assert opened == []


# --- ac_002: disabled acceptance neither registers nor triggers --------------


def test_disabled_switch_does_not_register_or_trigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    triggers: list[AutomaticLearningCollector] = []
    original = AutomaticLearningCollector.trigger

    def spy(self: AutomaticLearningCollector) -> LearningAutoCollectionResult:
        triggers.append(self)
        return original(self)

    monkeypatch.setattr(AutomaticLearningCollector, "trigger", spy)

    enabled_env = _env(tmp_path / "enabled")
    enabled_report = _report(enabled_env, "obs_one", "obs_two")
    enabled_queue = FakeQueue()
    expected = _accept(enabled_env, enabled_queue, enabled_report, ENABLED)
    assert len(triggers) == 1
    assert len(_items(enabled_env)) == 2
    assert len(_proposal_dirs(enabled_env)) == 2

    env = _env(tmp_path / "disabled")
    report = _report(env, "obs_one", "obs_two")
    queue = FakeQueue()
    ref = _accept(env, queue, report, DISABLED)

    assert _ref_facts(env, ref) == _ref_facts(enabled_env, expected)
    assert [p.receipt for p in queue.publications] == [
        p.receipt for p in enabled_queue.publications
    ]
    assert [p.checkpoint_sequence for p in queue.publications] == [0]
    assert env.artifacts.get(report.artifact_id).integrity.sha256 == report.integrity.sha256
    assert len(triggers) == 1  # no trigger for the disabled acceptance
    assert not env.store_root.exists()
    assert _items(env) == []
    assert _proposal_dirs(env) == []
    assert ProjectLearningStore(env.project).list() == ()


# --- ac_003: disabled history is byte-identical; explicit entries work -------


def _history(env: Env, queue: FakeQueue) -> None:
    """Produce work items, cursor, proposals and every failure record kind."""
    _accept(env, queue, _report(env, "obs_hist"), ENABLED)
    tampered = _report(env, "obs_tampered")
    env.artifacts.put(tampered)
    queue.publish(tampered, sha256="d" * 64)
    store = LearningWorkItemStore(env.store_root)
    reconcile_learning_work_items(
        store,
        ownership=env.ownership(tampered.task_id),
        queue=queue,
        artifacts=env.artifacts,
    )
    failing = _report(env, "obs_batch_fail")
    registrar = LearningWorkItemRegistrar(env.store_root, env.ownership(failing.task_id))
    AcceptedArtifactStore(
        env.artifacts,
        cast(MySqlRoleQueue, queue),
        failing.task_id,
        cast(WorkerExecutionGuard, FakeGuard(FakeLease(queue))),
        learning_registrar=registrar,
    ).put(failing)
    path = env.artifacts_root / f"{failing.artifact_id}.json"
    saved = path.read_bytes()
    path.unlink()
    assert _collector(env).trigger().failed_count == 1
    path.write_bytes(saved)

    def boom(project: ProjectWorkspace, **kwargs: object) -> object:
        raise OSError("disk unavailable")

    broken = _collector(env, process_batch=boom)
    assert broken.trigger().status is LearningAutoCollectionStatus.FAILED

    batch = LearningBatchStore(env.store_root, read_only=True)
    assert batch.latest_cursor() is not None
    assert store.list_failures()  # registration failure
    assert broken.list_failures()  # automatic-collection failure
    statuses = {batch.status(i) for i in _items(env)}
    assert statuses == {LearningWorkItemStatus.PROCESSED, LearningWorkItemStatus.FAILED}
    assert _proposal_dirs(env)


def test_disabled_switch_leaves_history_byte_identical(tmp_path: Path) -> None:
    env = _env(tmp_path)
    queue = FakeQueue()
    _history(env, queue)
    collection_before = _tree(env.store_root.parent)
    proposals_before = _tree(env.proposals_root)
    items_before = _items(env)
    views_before = [v.to_wire() for v in ProjectLearningStore(env.project).list()]

    for observation in ("obs_off_one", "obs_off_two"):
        ref = _accept(env, queue, _report(env, observation), DISABLED)
        assert ref.sha256 == env.reports[-1].integrity.sha256

    assert _tree(env.store_root.parent) == collection_before
    assert _tree(env.proposals_root) == proposals_before
    assert _items(env) == items_before
    assert [v.to_wire() for v in ProjectLearningStore(env.project).list()] == views_before


def _explicit_scenario(env: Env, policy: ExecutionRetryPolicy) -> dict[str, object]:
    queue = FakeQueue()
    first = _report(env, "obs_a", "obs_b")
    second = _report(env, "obs_c")
    _accept(env, queue, first, policy)
    _accept(env, queue, second, policy)
    store = LearningWorkItemStore(env.store_root)
    reconciled = reconcile_learning_work_items(
        store, ownership=env.ownership(first.task_id), queue=queue, artifacts=env.artifacts
    )
    retried = 0
    if not policy.automatic_learning_collection:
        # Explicit batch with one unreadable source, then explicit retry of the failure.
        path = env.artifacts_root / f"{second.artifact_id}.json"
        saved = path.read_bytes()
        path.unlink()
        batch = process_learning_work_item_batch(
            env.project,
            repository_id=env.repository_id,
            store_root=env.store_root,
            clock=lambda: NOW,
        )
        assert len(batch.processed) == 2 and len(batch.failed) == 1
        path.write_bytes(saved)
        retry = retry_failed_learning_work_items(
            env.project,
            repository_id=env.repository_id,
            store_root=env.store_root,
            work_item_ids=[batch.failed[0].work_item_id],
            clock=lambda: NOW,
        )
        assert retry.rejected == () and retry.failed == ()
        retried = len(retry.processed)
    views = ProjectLearningStore(env.project).collect(collected_at=NOW)
    batch_store = LearningBatchStore(env.store_root, read_only=True)
    outcomes = {}
    for work_item_id in _items(env):
        outcome = batch_store.find_outcome(work_item_id)
        assert outcome is not None
        item = store.find_item(work_item_id)
        assert item is not None
        outcomes[item.event.observation_id] = outcome.proposal_id
    assert {v.proposal.proposal_id for v in views} == set(outcomes.values())
    return {
        "items": len(reconciled.registered) + len(reconciled.existing),
        "skipped": reconciled.skipped,
        "observations": sorted(outcomes),
        "proposals": len(views),
        "proposal_dirs": len(_proposal_dirs(env)),
        "retried": retried,
    }


def test_explicit_entry_points_work_while_disabled(tmp_path: Path) -> None:
    enabled = _explicit_scenario(_env(tmp_path / "enabled"), ENABLED)
    disabled_env = _env(tmp_path / "disabled")
    disabled = _explicit_scenario(disabled_env, DISABLED)

    assert disabled.pop("retried") == 1
    assert enabled.pop("retried") == 0
    assert disabled == enabled
    assert disabled == {
        "items": 3,
        "skipped": (),
        "observations": ["obs_a", "obs_b", "obs_c"],
        "proposals": 3,
        "proposal_dirs": 3,
    }
    # A repeated explicit collect is still idempotent while disabled.
    before = _tree(disabled_env.proposals_root)
    ProjectLearningStore(disabled_env.project).collect(collected_at=NOW)
    assert _tree(disabled_env.proposals_root) == before


# --- ac_004: re-enabling resumes the cursor without duplicates ---------------


def test_reenabled_switch_resumes_cursor_without_duplicates(tmp_path: Path) -> None:
    env = _env(tmp_path)
    queue = FakeQueue()
    first = _report(env, "obs_before")
    _accept(env, queue, first, ENABLED)
    batch = LearningBatchStore(env.store_root, read_only=True)
    cursor_one = batch.latest_cursor()
    assert cursor_one is not None and cursor_one.sequence == 1
    old_item = _event_id(env, first, "obs_before")
    old_outcome = batch.find_outcome(old_item)
    assert old_outcome is not None
    cursor_files = {p.name: p.read_bytes() for p in env.store_root.glob("batch-cursors-*.json")}
    state = _tree(env.store_root.parent)

    off = _report(env, "obs_while_off")
    _accept(env, queue, off, DISABLED)
    assert _tree(env.store_root.parent) == state

    on = _report(env, "obs_after")
    _accept(env, queue, on, ENABLED)
    cursor_two = batch.latest_cursor()
    assert cursor_two is not None and cursor_two.sequence == 2
    assert cursor_two.previous_cursor_sha256 == cursor_one.record_sha256()
    assert cursor_two.after_work_item_id == _event_id(env, on, "obs_after")

    # The report accepted while disabled is repaired explicitly and then batched.
    reconcile_learning_work_items(
        LearningWorkItemStore(env.store_root),
        ownership=env.ownership(off.task_id),
        queue=queue,
        artifacts=env.artifacts,
    )
    assert _collector(env).trigger().processed_count == 1
    latest = batch.latest_cursor()
    assert latest is not None and latest.sequence == 3
    for name, content in cursor_files.items():
        assert (env.store_root / name).read_bytes() == content

    proposal_ids = []
    for work_item_id in _items(env):
        outcome = batch.find_outcome(work_item_id)
        assert outcome is not None
        proposal_ids.append(outcome.proposal_id)
    assert len(proposal_ids) == len(set(proposal_ids)) == 3
    assert batch.find_outcome(old_item) == old_outcome
    assert proposal_ids.count(old_outcome.proposal_id) == 1
    assert _proposal_ids(env) == sorted(proposal_ids)
    ProjectLearningStore(env.project).collect(collected_at=NOW)
    assert _proposal_ids(env) == sorted(proposal_ids)


# --- ac_005: bounded, auditable, idempotent backfill -------------------------


def test_backfill_respects_default_and_explicit_limit(tmp_path: Path) -> None:
    env = _env(tmp_path / "default")
    queue = FakeQueue()
    total = DEFAULT_BACKFILL_LIMIT + 5
    for index in range(total):
        _historical(env, queue, _report(env, f"obs_{index:03d}"))

    first = _backfill(env, queue)
    assert first.limit == DEFAULT_BACKFILL_LIMIT
    assert len(first.backfilled) == DEFAULT_BACKFILL_LIMIT and first.remaining is True
    assert first.already_registered_count == 0 and first.skipped == ()
    assert len(_items(env)) == DEFAULT_BACKFILL_LIMIT

    second = _backfill(env, queue)
    assert len(second.backfilled) == 5 and second.remaining is False
    assert second.already_registered_count == DEFAULT_BACKFILL_LIMIT
    assert len(_items(env)) == total
    done = {e.artifact_id for e in first.backfilled} | {e.artifact_id for e in second.backfilled}
    assert done == {r.artifact_id for r in env.reports}

    explicit_env = _env(tmp_path / "explicit")
    explicit_queue = FakeQueue()
    for index in range(7):
        _historical(explicit_env, explicit_queue, _report(explicit_env, f"obs_{index}"))
    runs = [_backfill(explicit_env, explicit_queue, limit=3) for _ in range(4)]
    assert [len(r.backfilled) for r in runs] == [3, 3, 1, 0]
    assert [r.remaining for r in runs] == [True, True, False, False]
    assert [r.already_registered_count for r in runs] == [0, 3, 6, 7]
    assert all(r.limit == 3 for r in runs)
    assert len(_items(explicit_env)) == 7
    maximum = _backfill(explicit_env, explicit_queue, limit=MAX_BACKFILL_LIMIT)
    assert maximum.backfilled == () and maximum.already_registered_count == 7


def test_backfill_records_auditable_backfilled_and_skipped(tmp_path: Path) -> None:
    env = _env(tmp_path)
    queue = FakeQueue()
    good = _report(env, "obs_good_one", "obs_good_two")
    empty = _report(env)
    retired = _report(env, "obs_retired")
    tampered = _report(env, "obs_tampered")
    for report in (good, empty, retired):
        _historical(env, queue, report)
    queue.rejected.add(retired.artifact_id)
    env.artifacts.put(tampered)
    queue.publish(tampered, sha256="d" * 64)
    artifacts_before = _tree(env.artifacts_root)

    result = _backfill(env, queue)

    (entry,) = result.backfilled
    assert entry.artifact_id == good.artifact_id and entry.task_id == good.task_id
    assert set(entry.registered_work_item_ids) == {
        _event_id(env, good, "obs_good_one"),
        _event_id(env, good, "obs_good_two"),
    }
    assert entry.existing_work_item_ids == ()
    reasons = {skip.artifact_id: skip.reason for skip in result.skipped}
    assert reasons == {
        empty.artifact_id: LearningBackfillSkipReason.NO_OBSERVATIONS,
        retired.artifact_id: LearningBackfillSkipReason.RETIRED,
        tampered.artifact_id: LearningBackfillSkipReason.DIGEST_MISMATCH,
    }
    assert result.remaining is False

    (audit,) = list_learning_backfill_audits(LearningWorkItemStore(env.store_root))
    assert audit.repository_id == env.repository_id
    assert audit.limit == DEFAULT_BACKFILL_LIMIT
    assert audit.backfilled == result.backfilled
    assert audit.skipped == result.skipped
    assert audit.skipped_overflow_count == 0
    assert audit.already_registered_count == 0 and audit.remaining is False
    assert "created_at" not in audit.to_wire()

    # The rerun records its own audit; an identical rerun deduplicates.
    rerun = _backfill(env, queue)
    assert rerun.backfilled == () and rerun.already_registered_count == 1
    _backfill(env, queue)
    audits = list_learning_backfill_audits(LearningWorkItemStore(env.store_root))
    keys = {a.audit_key for a in audits}
    assert len(audits) == 2 and len(keys) == 2
    assert audit.audit_key in keys
    assert _tree(env.artifacts_root) == artifacts_before
    assert _proposal_dirs(env) == []


def test_backfill_skips_reports_without_observations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path)
    queue = FakeQueue()

    def forbidden(self: ProjectLearningStore, *args: object, **kwargs: object) -> object:
        raise AssertionError("backfill must not propose or synthesize discoveries")

    monkeypatch.setattr(ProjectLearningStore, "collect", forbidden)
    monkeypatch.setattr(ProjectLearningStore, "propose_observation_event", forbidden)
    empty_qa = _report(env)
    _historical(env, queue, empty_qa)
    implementation = env.artifacts.get(make_implementation_artifact().artifact_id)
    queue.publish(implementation)
    artifacts_before = _tree(env.artifacts_root)

    result = _backfill(env, queue)

    assert result.backfilled == () and result.remaining is False
    assert [(s.artifact_id, s.reason) for s in result.skipped] == [
        (empty_qa.artifact_id, LearningBackfillSkipReason.NO_OBSERVATIONS),
        (implementation.artifact_id, LearningBackfillSkipReason.NO_OBSERVATIONS),
    ]
    assert all(s.observation_id is None for s in result.skipped)
    assert _items(env) == []
    assert _proposal_dirs(env) == []
    assert _tree(env.artifacts_root) == artifacts_before


def test_backfill_rerun_is_idempotent(tmp_path: Path) -> None:
    env = _env(tmp_path)
    queue = FakeQueue()
    for index in range(5):
        _historical(env, queue, _report(env, f"obs_{index}_a", f"obs_{index}_b"))

    runs = [_backfill(env, queue, limit=2) for _ in range(3)]
    assert [len(r.backfilled) for r in runs] == [2, 2, 1]
    assert runs[-1].remaining is False
    items = _items(env)
    assert len(items) == 10
    files = _tree(env.store_root)

    replay = _backfill(env, queue, limit=2)
    assert replay.backfilled == () and replay.skipped == ()
    assert replay.already_registered_count == 5 and replay.remaining is False
    assert _items(env) == items
    changed = {k for k, v in _tree(env.store_root).items() if files.get(k) != v}
    assert all(name.startswith("backfill-audits-") for name in changed)
    assert _proposal_dirs(env) == []

    # Proposals come only from the shared path, once per observation.
    ProjectLearningStore(env.project).collect(collected_at=NOW)
    proposals = _proposal_ids(env)
    assert len(proposals) == 10
    _backfill(env, queue)
    process_learning_work_item_batch(
        env.project, repository_id=env.repository_id, store_root=env.store_root, clock=lambda: NOW
    )
    assert _proposal_ids(env) == proposals
    assert _items(env) == items


def test_backfill_works_while_switch_disabled(tmp_path: Path) -> None:
    env = _env(tmp_path)
    queue = FakeQueue()
    reports = [_report(env, "obs_x"), _report(env, "obs_y", "obs_z")]
    for report in reports:
        _accept(env, queue, report, DISABLED)
    assert _items(env) == [] and not env.store_root.exists()

    result = _backfill(env, queue)

    expected = {
        _event_id(env, reports[0], "obs_x"),
        _event_id(env, reports[1], "obs_y"),
        _event_id(env, reports[1], "obs_z"),
    }
    assert {i for e in result.backfilled for i in e.registered_work_item_ids} == expected
    assert set(_items(env)) == expected
    assert _proposal_dirs(env) == []
    batch = process_learning_work_item_batch(
        env.project, repository_id=env.repository_id, store_root=env.store_root, clock=lambda: NOW
    )
    assert len(batch.processed) == 3
    proposals = _proposal_ids(env)
    ProjectLearningStore(env.project).collect(collected_at=NOW)
    assert _proposal_ids(env) == proposals and len(proposals) == 3


class CountingQueue(FakeQueue):
    def __init__(self) -> None:
        super().__init__()
        self.reads = 0

    def admission(self, task_id: str) -> object | None:
        self.reads += 1
        return super().admission(task_id)

    def accepted(self, task_id: str) -> tuple[AcceptedRoleArtifact, ...]:
        self.reads += 1
        return super().accepted(task_id)


@pytest.mark.parametrize("limit", (0, -1, MAX_BACKFILL_LIMIT + 1, True, False, 1.0, 2.5, "5", None))
def test_backfill_rejects_invalid_limit_without_writes(tmp_path: Path, limit: Any) -> None:
    env = _env(tmp_path)
    queue = CountingQueue()
    _historical(env, queue, _report(env, "obs_limit"))
    store = LearningWorkItemStore(env.store_root)
    state = _tree(env.store_root.parent)
    artifacts = _tree(env.artifacts_root)
    reads = queue.reads

    with pytest.raises(ValueError):
        backfill_learning_work_items(
            store,
            team_id=env.project.manifest.team_id,
            project_id=env.project.manifest.project_id,
            repository_id=env.repository_id,
            task_ids=[env.reports[0].task_id],
            queue=queue,
            artifacts=env.artifacts,
            limit=limit,
        )

    assert queue.reads == reads
    assert _tree(env.store_root.parent) == state
    assert _tree(env.artifacts_root) == artifacts
    assert _items(env) == []
    assert list_learning_backfill_audits(store) == ()
