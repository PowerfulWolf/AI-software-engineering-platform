"""L6 bounded batch processing, persisted cursor and explicit retry of work items."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ai_software_engineer.artifacts import FileArtifactStore, seal_artifact
from ai_software_engineer.domain import Artifact
from ai_software_engineer.domain.artifact import ProjectObservation
from ai_software_engineer.learning import (
    DecideLearningProposal,
    LearningDecisionAction,
    LearningTarget,
    LearningTrigger,
    ProjectLearningStore,
    ProjectObservationEvidence,
)
from ai_software_engineer.learning_batch import (
    DETAIL_LIMIT,
    LearningBatchError,
    LearningBatchErrorCode,
    LearningBatchFailureReason,
    LearningBatchResult,
    LearningBatchStore,
    LearningRetryRejectionReason,
    LearningRetryResult,
    LearningWorkItemStatus,
    learning_work_item_status,
    process_learning_work_item_batch,
    retry_failed_learning_work_items,
)
from ai_software_engineer.learning_events import LearningCollectionEvent
from ai_software_engineer.learning_work_items import (
    LearningCollectionWorkItem,
    LearningWorkItemStore,
    WorkItemPutOutcome,
)
from ai_software_engineer.project_workspace import ProjectWorkspace
from ai_software_engineer.team_workspace import TeamWorkspace
from tests.domain.factories import (
    make_implementation_artifact,
    make_plan_artifact,
    make_qa_artifact,
)

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
UNKNOWN_ID = "learning_event_" + "0" * 64


@dataclass
class Env:
    tmp: Path
    team_root: Path
    project: ProjectWorkspace
    repository_id: str
    artifacts_root: Path
    store_root: Path
    reports: list[Artifact] = field(default_factory=list)

    @property
    def proposals_root(self) -> Path:
        return self.project.root / "specs" / "learning"

    def artifact_path(self, artifact_id: str) -> Path:
        return self.artifacts_root / f"{artifact_id}.json"


def _env(tmp_path: Path) -> Env:
    team = TeamWorkspace.initialize(tmp_path / "platform", team_id="team_ai", name="Team")
    project = team.project_registry().register(project_id="project_batch", name="Batch")
    code = tmp_path / "code"
    code.mkdir()
    repository = project.repository_registry().register(code)
    artifacts = FileArtifactStore(repository.directory("artifacts"))
    artifacts.put(seal_artifact(make_plan_artifact(), validated_at=NOW))
    artifacts.put(seal_artifact(make_implementation_artifact(), validated_at=NOW))
    return Env(
        tmp=tmp_path,
        team_root=team.root,
        project=project,
        repository_id=repository.repository_id,
        artifacts_root=repository.directory("artifacts"),
        store_root=repository.directory("state") / "learning-collection",
    )


def _add_report(env: Env, *observation_ids: str) -> Artifact:
    base = make_qa_artifact()
    observations = tuple(
        ProjectObservation(
            observation_id=observation_id,
            title=f"Observation {observation_id}",
            fact=f"Refund {observation_id} uses the original payment ID.",
            applicability="Refund processing in this repository.",
            evidence_ids=(base.evidence[0].evidence_id,),
        )
        for observation_id in observation_ids
    )
    report = seal_artifact(
        base.model_copy(
            update={
                "artifact_id": f"art_qa_batch_{len(env.reports) + 1:03d}",
                "content": base.content.model_copy(update={"project_observations": observations}),
            }
        ),
        validated_at=NOW,
    )
    FileArtifactStore(env.artifacts_root).put(report)
    env.reports.append(report)
    return report


def _register(env: Env, report: Artifact, observation_id: str) -> str:
    event = LearningCollectionEvent.create(
        team_id=env.project.manifest.team_id,
        project_id=env.project.manifest.project_id,
        repository_id=env.repository_id,
        task_id=report.task_id,
        run_id=report.producer.run_id,
        role=report.producer.role.value,
        artifact_id=report.artifact_id,
        artifact_sha256=report.integrity.sha256,
        source_revision=report.source_revision,
        observation_id=observation_id,
    )
    item = LearningCollectionWorkItem.from_event(event)
    assert LearningWorkItemStore(env.store_root).put_item(item) is WorkItemPutOutcome.REGISTERED
    return event.event_id


def _register_many(env: Env, count: int) -> list[str]:
    ids: list[str] = []
    while len(ids) < count:
        size = min(8, count - len(ids))
        observation_ids = tuple(f"obs_{len(env.reports) + 1}_{k}" for k in range(size))
        report = _add_report(env, *observation_ids)
        ids.extend(_register(env, report, observation_id) for observation_id in observation_ids)
    return ids


def _register_one(env: Env) -> tuple[str, Artifact]:
    observation_id = f"obs_single_{len(env.reports) + 1}"
    report = _add_report(env, observation_id)
    return _register(env, report, observation_id), report


def _process(env: Env, **kwargs: object) -> LearningBatchResult:
    return process_learning_work_item_batch(
        env.project,
        repository_id=env.repository_id,
        store_root=env.store_root,
        clock=lambda: NOW,
        **kwargs,  # type: ignore[arg-type]
    )


def _retry(env: Env, ids: list[str]) -> LearningRetryResult:
    return retry_failed_learning_work_items(
        env.project,
        repository_id=env.repository_id,
        store_root=env.store_root,
        work_item_ids=ids,
        clock=lambda: NOW,
    )


def _tree(root: Path) -> dict[str, str]:
    if not root.exists():
        return {}
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _cursor_files(env: Env) -> dict[str, bytes]:
    return {
        path.name: path.read_bytes()
        for path in sorted(env.store_root.glob("batch-cursors*"))
        if path.is_file()
    }


def _failure_files(env: Env) -> dict[str, bytes]:
    return {
        path.name: path.read_bytes()
        for path in sorted(env.store_root.glob("batch-failures*"))
        if path.is_file()
    }


def _processed_ids(result: LearningBatchResult | LearningRetryResult) -> list[str]:
    return [item.work_item_id for item in result.processed]


def _break(env: Env, report: Artifact) -> bytes:
    path = env.artifact_path(report.artifact_id)
    saved = path.read_bytes()
    path.unlink()
    return saved


def test_batch_size_default_limits_processing_to_20(tmp_path: Path) -> None:
    env = _env(tmp_path)
    ids = _register_many(env, 25)

    first = _process(env)

    assert len(first.processed) == 20
    assert first.failed == () and first.skipped == ()
    assert first.cursor_sequence == 1
    assert _processed_ids(first) == sorted(ids)[:20]
    second = _process(env)
    assert _processed_ids(second) == sorted(ids)[20:]
    assert second.cursor_sequence == 2
    assert all(
        learning_work_item_status(store_root=env.store_root, work_item_id=work_item_id)
        is LearningWorkItemStatus.PROCESSED
        for work_item_id in ids
    )


def test_batch_size_configurable_bounds_processing(tmp_path: Path) -> None:
    env = _env(tmp_path)
    ids = _register_many(env, 5)

    result = _process(env, batch_size=3)

    assert _processed_ids(result) == sorted(ids)[:3]
    assert result.cursor == sorted(ids)[2]
    pending = [
        work_item_id
        for work_item_id in ids
        if learning_work_item_status(store_root=env.store_root, work_item_id=work_item_id)
        is LearningWorkItemStatus.PENDING
    ]
    assert sorted(pending) == sorted(ids)[3:]
    assert len(_process(env, batch_size=1).processed) == 1


@pytest.mark.parametrize("batch_size", (0, -1, 1001, True, False, 2.0, "3", None))
def test_invalid_batch_size_rejected_without_writes(tmp_path: Path, batch_size: object) -> None:
    env = _env(tmp_path)
    _register_many(env, 3)
    before = _tree(tmp_path)

    with pytest.raises(LearningBatchError) as raised:
        _process(env, batch_size=batch_size)

    assert raised.value.code is LearningBatchErrorCode.BATCH_SIZE
    assert _tree(tmp_path) == before
    assert not env.proposals_root.exists()
    assert _cursor_files(env) == {}
    assert not list(env.store_root.glob("batch-*"))


def test_restart_resumes_from_persisted_cursor(tmp_path: Path) -> None:
    env = _env(tmp_path)
    ids = _register_many(env, 5)

    seen: list[str] = []
    sequences: list[int] = []
    for _ in range(3):
        # Each call is a fresh processor: nothing but persisted records carries over.
        result = _process(env, batch_size=2)
        seen.extend(_processed_ids(result))
        sequences.append(result.cursor_sequence)

    assert seen == sorted(ids)
    assert len(seen) == len(set(seen))
    assert sequences == [1, 2, 3]
    assert len(_cursor_files(env)) == 3
    latest = LearningBatchStore(env.store_root, read_only=True).latest_cursor()
    assert latest is not None and latest.sequence == 3
    assert latest.after_work_item_id == sorted(ids)[-1]
    idle = _process(env, batch_size=2)
    assert idle.processed == () and idle.cursor_sequence == 3
    assert len(_cursor_files(env)) == 3


def test_processing_order_is_stable(tmp_path: Path) -> None:
    stepwise = _env(tmp_path / "stepwise")
    stepwise_ids = _register_many(stepwise, 6)
    stepped: list[str] = []
    for _ in range(3):
        stepped.extend(_processed_ids(_process(stepwise, batch_size=2)))

    single = _env(tmp_path / "single")
    single_ids = _register_many(single, 6)
    once = _processed_ids(_process(single, batch_size=10))

    assert stepped == sorted(stepwise_ids)
    assert once == sorted(single_ids)


def test_late_registered_item_before_cursor_is_not_skipped(tmp_path: Path) -> None:
    env = _env(tmp_path)
    initial = _register_many(env, 8)
    first = _process(env, batch_size=8)
    assert first.cursor == max(initial)

    candidates = tuple(f"obs_late_{k}" for k in range(8))
    report = _add_report(env, *candidates)
    events = {
        observation_id: LearningCollectionEvent.create(
            team_id=env.project.manifest.team_id,
            project_id=env.project.manifest.project_id,
            repository_id=env.repository_id,
            task_id=report.task_id,
            run_id=report.producer.run_id,
            role=report.producer.role.value,
            artifact_id=report.artifact_id,
            artifact_sha256=report.integrity.sha256,
            source_revision=report.source_revision,
            observation_id=observation_id,
        ).event_id
        for observation_id in candidates
    }
    late_observation = min(events, key=lambda key: events[key])
    assert events[late_observation] < max(initial)
    late = _register(env, report, late_observation)

    result = _process(env, batch_size=5)

    assert _processed_ids(result) == [late]
    assert result.cursor_sequence == 2
    assert (
        learning_work_item_status(store_root=env.store_root, work_item_id=late)
        is LearningWorkItemStatus.PROCESSED
    )


def test_work_item_produces_pending_observation_proposal(tmp_path: Path) -> None:
    env = _env(tmp_path)
    work_item_id, report = _register_one(env)

    result = _process(env)

    (processed,) = result.processed
    assert processed.work_item_id == work_item_id
    (view,) = ProjectLearningStore(env.project).list()
    assert view.proposal.proposal_id == processed.proposal_id
    assert view.proposal.trigger is LearningTrigger.PROJECT_OBSERVATION
    assert view.authorization is None and view.decision is None
    directory = env.proposals_root / view.proposal.proposal_id
    assert not (directory / "authorization.json").exists()
    assert not (directory / "decision.json").exists()
    outcome = LearningBatchStore(env.store_root, read_only=True).find_outcome(work_item_id)
    assert outcome is not None
    assert outcome.event_id == work_item_id
    assert outcome.proposal_id == view.proposal.proposal_id
    assert outcome.proposal_sha256 == view.proposal.proposal_sha256
    evidence = view.proposal.evidence[0]
    assert isinstance(evidence, ProjectObservationEvidence)
    assert evidence.artifact_id == report.artifact_id


def test_batch_proposal_identity_matches_explicit_collect(tmp_path: Path) -> None:
    batch_first = _env(tmp_path / "batch_first")
    _register_many(batch_first, 3)
    batch_ids = {item.proposal_id for item in _process(batch_first).processed}
    before = _tree(batch_first.proposals_root)
    collected = ProjectLearningStore(batch_first.project).collect(
        collected_at=NOW + timedelta(days=1)
    )
    assert {view.proposal.proposal_id for view in collected} == batch_ids
    assert _tree(batch_first.proposals_root) == before

    collect_first = _env(tmp_path / "collect_first")
    _register_many(collect_first, 3)
    explicit = ProjectLearningStore(collect_first.project).collect(collected_at=NOW)
    explicit_ids = {view.proposal.proposal_id for view in explicit}
    snapshot = _tree(collect_first.proposals_root)
    result = _process(collect_first)
    assert {item.proposal_id for item in result.processed} == explicit_ids
    assert len(explicit_ids) == 3
    assert _tree(collect_first.proposals_root) == snapshot


def test_repeated_runs_do_not_duplicate_proposals(tmp_path: Path) -> None:
    env = _env(tmp_path)
    _register_many(env, 4)
    assert len(_process(env).processed) == 4
    proposals = _tree(env.proposals_root)
    outcomes = {p.name: p.read_bytes() for p in env.store_root.glob("batch-outcomes*")}

    for _ in range(3):
        replay = _process(env)
        assert replay.processed == () and replay.failed == ()

    assert _tree(env.proposals_root) == proposals
    assert len(list(env.proposals_root.iterdir())) == 4
    assert {p.name: p.read_bytes() for p in env.store_root.glob("batch-outcomes*")} == outcomes


@pytest.mark.parametrize("action", (LearningDecisionAction.APPROVE, LearningDecisionAction.REJECT))
def test_approved_proposal_not_overwritten_by_batch(
    tmp_path: Path, action: LearningDecisionAction
) -> None:
    env = _env(tmp_path)
    report = _add_report(env, "obs_decided")
    store = ProjectLearningStore(env.project)
    (view,) = store.collect(collected_at=NOW)
    proposal = view.proposal
    store.decide(
        proposal.proposal_id,
        DecideLearningProposal(
            proposal_sha256=proposal.proposal_sha256,
            action=action,
            target=LearningTarget.KNOWLEDGE,
            operator_id="owner",
            rationale="Human decision on scoped background.",
        ),
        decided_at=NOW,
    )
    directory = env.proposals_root / proposal.proposal_id
    decided = _tree(directory)
    assert {"proposal.json", "authorization.json", "decision.json"} <= set(decided)
    work_item_id = _register(env, report, "obs_decided")

    saved = _break(env, report)
    failed = _process(env)
    assert [f.work_item_id for f in failed.failed] == [work_item_id]
    env.artifact_path(report.artifact_id).write_bytes(saved)
    retried = _retry(env, [work_item_id])
    assert [item.proposal_id for item in retried.processed] == [proposal.proposal_id]
    assert _process(env).processed == ()
    assert _retry(env, [work_item_id]).rejected[0].reason is (
        LearningRetryRejectionReason.NOT_FAILED
    )
    direct = store.propose_observation_event(
        LearningWorkItemStore(env.store_root).find_item(work_item_id).event,  # type: ignore[union-attr]
        collected_at=NOW + timedelta(days=2),
    )

    assert _tree(directory) == decided
    assert direct.decision is not None and direct.decision.action is action
    assert direct.authorization is not None


@pytest.mark.parametrize("damage", ("delete", "tamper"))
def test_single_item_failure_recorded_and_isolated(tmp_path: Path, damage: str) -> None:
    env = _env(tmp_path)
    items = dict(_register_one(env) for _ in range(3))
    ordered = sorted(items)
    middle = items[ordered[1]]
    path = env.artifact_path(middle.artifact_id)
    if damage == "delete":
        path.unlink()
        expected = LearningBatchFailureReason.SOURCE_MISSING
    else:
        path.write_text("{}", encoding="utf-8")
        expected = LearningBatchFailureReason.SOURCE_UNREADABLE

    result = _process(env, batch_size=3)

    assert _processed_ids(result) == [ordered[0], ordered[2]]
    (failure,) = result.failed
    assert failure.work_item_id == ordered[1]
    assert failure.reason_code is expected
    assert failure.attempt == 1
    assert len(failure.detail) <= DETAIL_LIMIT
    assert result.cursor == ordered[2] and result.cursor_sequence == 1
    assert (
        learning_work_item_status(store_root=env.store_root, work_item_id=ordered[1])
        is LearningWorkItemStatus.FAILED
    )
    assert LearningBatchStore(env.store_root, read_only=True).failures(ordered[1]) == (failure,)
    assert len(ProjectLearningStore(env.project).list()) == 2


def test_scope_mismatch_is_an_isolated_failure(tmp_path: Path) -> None:
    env = _env(tmp_path)
    work_item_id, _ = _register_one(env)

    result = process_learning_work_item_batch(
        env.project,
        repository_id="repository_other",
        store_root=env.store_root,
        clock=lambda: NOW,
    )

    assert result.processed == ()
    assert [(f.work_item_id, f.reason_code) for f in result.failed] == [
        (work_item_id, LearningBatchFailureReason.SCOPE_MISMATCH)
    ]
    assert not env.proposals_root.exists() or not any(env.proposals_root.iterdir())


def test_failure_detail_is_redacted_and_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path)
    work_item_id, _ = _register_one(env)
    secret_value = secrets.token_hex(24)

    def explode(self: ProjectLearningStore, *args: object, **kwargs: object) -> object:
        raise RuntimeError(f"provider failed token={secret_value} " + "x" * 4000)

    monkeypatch.setattr(ProjectLearningStore, "propose_observation_event", explode)

    result = _process(env)

    (failure,) = result.failed
    assert failure.reason_code is LearningBatchFailureReason.UNEXPECTED_ERROR
    assert secret_value not in failure.detail
    assert failure.detail.startswith("RuntimeError")
    assert len(failure.detail) <= DETAIL_LIMIT
    (stored,) = LearningBatchStore(env.store_root, read_only=True).failures(work_item_id)
    assert stored == failure
    for path in env.store_root.rglob("*"):
        if path.is_file():
            assert secret_value not in path.read_text(encoding="utf-8", errors="replace")


def test_failed_item_not_auto_retried_by_batch(tmp_path: Path) -> None:
    env = _env(tmp_path)
    work_item_id, report = _register_one(env)
    saved = _break(env, report)
    assert len(_process(env).failed) == 1
    env.artifact_path(report.artifact_id).write_bytes(saved)
    cursors = _cursor_files(env)

    for _ in range(2):
        replay = _process(env)
        assert replay.processed == () and replay.failed == ()

    assert (
        learning_work_item_status(store_root=env.store_root, work_item_id=work_item_id)
        is LearningWorkItemStatus.FAILED
    )
    assert len(LearningBatchStore(env.store_root, read_only=True).failures(work_item_id)) == 1
    assert _cursor_files(env) == cursors
    assert not env.proposals_root.exists() or not any(env.proposals_root.iterdir())


def _two_failed(env: Env) -> tuple[tuple[str, Artifact, bytes], tuple[str, Artifact, bytes]]:
    a_id, a_report = _register_one(env)
    b_id, b_report = _register_one(env)
    a_saved, b_saved = _break(env, a_report), _break(env, b_report)
    result = _process(env)
    assert {f.work_item_id for f in result.failed} == {a_id, b_id}
    return (a_id, a_report, a_saved), (b_id, b_report, b_saved)


def test_explicit_retry_only_affects_specified_item(tmp_path: Path) -> None:
    env = _env(tmp_path)
    (a_id, a_report, a_saved), (b_id, _, _) = _two_failed(env)
    env.artifact_path(a_report.artifact_id).write_bytes(a_saved)
    cursors = _cursor_files(env)
    b_failures = LearningBatchStore(env.store_root, read_only=True).failures(b_id)

    result = _retry(env, [a_id])

    assert _processed_ids(result) == [a_id]
    assert result.failed == () and result.rejected == ()
    assert (
        learning_work_item_status(store_root=env.store_root, work_item_id=b_id)
        is LearningWorkItemStatus.FAILED
    )
    assert LearningBatchStore(env.store_root, read_only=True).failures(b_id) == b_failures
    assert _cursor_files(env) == cursors
    assert len(ProjectLearningStore(env.project).list()) == 1


def test_explicit_retry_succeeds_after_source_fixed(tmp_path: Path) -> None:
    env = _env(tmp_path)
    (a_id, a_report, a_saved), _ = _two_failed(env)

    still_broken = _retry(env, [a_id])
    assert still_broken.processed == ()
    (again,) = still_broken.failed
    assert again.attempt == 2
    assert again.reason_code is LearningBatchFailureReason.SOURCE_MISSING

    env.artifact_path(a_report.artifact_id).write_bytes(a_saved)
    fixed = _retry(env, [a_id])

    (processed,) = fixed.processed
    assert processed.work_item_id == a_id
    assert (
        learning_work_item_status(store_root=env.store_root, work_item_id=a_id)
        is LearningWorkItemStatus.PROCESSED
    )
    (view,) = ProjectLearningStore(env.project).list()
    assert view.proposal.proposal_id == processed.proposal_id
    assert view.authorization is None and view.decision is None


def test_retry_preserves_failure_history(tmp_path: Path) -> None:
    env = _env(tmp_path)
    (a_id, a_report, a_saved), _ = _two_failed(env)
    _retry(env, [a_id])
    history = LearningBatchStore(env.store_root, read_only=True).failures(a_id)
    files = _failure_files(env)
    assert [f.attempt for f in history] == [1, 2]

    env.artifact_path(a_report.artifact_id).write_bytes(a_saved)
    _retry(env, [a_id])

    assert LearningBatchStore(env.store_root, read_only=True).failures(a_id) == history
    assert _failure_files(env) == files


def test_retry_rejects_non_failed_or_unknown_items(tmp_path: Path) -> None:
    env = _env(tmp_path)
    processed_id, _ = _register_one(env)
    assert _processed_ids(_process(env)) == [processed_id]
    pending_id, _ = _register_one(env)
    before = _tree(tmp_path)

    result = _retry(env, [processed_id, UNKNOWN_ID, pending_id])

    assert result.processed == () and result.failed == ()
    assert [(r.work_item_id, r.reason) for r in result.rejected] == [
        (processed_id, LearningRetryRejectionReason.NOT_FAILED),
        (UNKNOWN_ID, LearningRetryRejectionReason.UNKNOWN),
        (pending_id, LearningRetryRejectionReason.NOT_FAILED),
    ]
    assert _tree(tmp_path) == before
    for invalid in ([], [processed_id, processed_id], ["not-an-event"], [UNKNOWN_ID] * 2):
        with pytest.raises(LearningBatchError) as raised:
            _retry(env, invalid)
        assert raised.value.code is LearningBatchErrorCode.RETRY_IDS
    with pytest.raises(LearningBatchError):
        _retry(env, [UNKNOWN_ID] + ["learning_event_" + f"{i:064x}" for i in range(1, 1001)])
    assert _tree(tmp_path) == before


def test_batch_never_publishes_or_selects_knowledge(tmp_path: Path) -> None:
    env = _env(tmp_path)
    selections = (
        env.team_root / "knowledge" / "selection.json",
        env.project.root / "knowledge" / "selection.json",
    )

    def snapshot() -> tuple[bytes | None, ...]:
        return tuple(path.read_bytes() if path.exists() else None for path in selections)

    before = snapshot()
    ids = _register_many(env, 3)
    broken_id, broken = _register_one(env)
    saved = _break(env, broken)
    result = _process(env)
    assert len(result.processed) == 3 and len(result.failed) == 1
    env.artifact_path(broken.artifact_id).write_bytes(saved)
    assert _processed_ids(_retry(env, [broken_id])) == [broken_id]

    views = ProjectLearningStore(env.project).list()
    assert len(views) == len(ids) + 1
    for view in views:
        assert view.authorization is None and view.decision is None
        directory = env.proposals_root / view.proposal.proposal_id
        assert sorted(p.name for p in directory.iterdir()) == ["proposal.json"]
    assert snapshot() == before
