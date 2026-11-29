"""L7 automatic Learning collection after report acceptance."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import secrets
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
from jsonschema import Draft202012Validator

from ai_software_engineer.artifacts import FileArtifactStore, seal_artifact
from ai_software_engineer.domain import Artifact
from ai_software_engineer.domain.artifact import ProjectObservation
from ai_software_engineer.learning import (
    DecideLearningProposal,
    LearningDecisionAction,
    LearningTarget,
    ProjectLearningStore,
)
from ai_software_engineer.learning_auto_collection import (
    AUTO_COLLECTION_LOCK_NAME,
    DETAIL_LIMIT,
    AutomaticLearningCollector,
    LearningAutoCollectionReason,
    LearningAutoCollectionResult,
    LearningAutoCollectionStatus,
)
from ai_software_engineer.learning_batch import (
    LearningBatchError,
    LearningBatchErrorCode,
    LearningBatchStore,
    LearningWorkItemStatus,
)
from ai_software_engineer.learning_events import TaskOwnership
from ai_software_engineer.learning_work_items import LearningWorkItemRegistrar
from ai_software_engineer.project_workspace import ProjectWorkspace
from ai_software_engineer.team_workspace import TeamWorkspace
from ai_software_engineer.work_queue.execution_store import MySqlRoleQueue
from ai_software_engineer.work_queue.worker import AcceptedArtifactStore, WorkerExecutionGuard
from tests.domain.factories import (
    make_implementation_artifact,
    make_plan_artifact,
    make_qa_artifact,
)
from tests.specs.test_learning_work_items import FakeGuard, FakeLease, FakeQueue

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
SCHEMA_PATH = (
    Path(__file__).resolve().parents[2] / "schemas" / "learning-auto-collection-failure.schema.json"
)


@dataclass
class Env:
    team_root: Path
    project: ProjectWorkspace
    repository_id: str
    artifacts_root: Path
    store_root: Path
    reports: list[Artifact] = field(default_factory=list)

    @property
    def proposals_root(self) -> Path:
        return self.project.root / "specs" / "learning"

    @property
    def artifacts(self) -> FileArtifactStore:
        return FileArtifactStore(self.artifacts_root)

    def ownership(self, task_id: str) -> TaskOwnership:
        return TaskOwnership(
            team_id=self.project.manifest.team_id,
            project_id=self.project.manifest.project_id,
            repository_id=self.repository_id,
            task_id=task_id,
        )


def _env(tmp_path: Path) -> Env:
    team = TeamWorkspace.initialize(tmp_path / "platform", team_id="team_ai", name="Team")
    project = team.project_registry().register(project_id="project_auto", name="Auto")
    code = tmp_path / "code"
    code.mkdir()
    repository = project.repository_registry().register(code)
    artifacts = FileArtifactStore(repository.directory("artifacts"))
    artifacts.put(seal_artifact(make_plan_artifact(), validated_at=NOW))
    artifacts.put(seal_artifact(make_implementation_artifact(), validated_at=NOW))
    return Env(
        team_root=team.root,
        project=project,
        repository_id=repository.repository_id,
        artifacts_root=repository.directory("artifacts"),
        store_root=repository.directory("state") / "learning-collection",
    )


def _report(env: Env, *observation_ids: str) -> Artifact:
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
                "artifact_id": f"art_qa_auto_{len(env.reports) + 1:03d}",
                "content": base.content.model_copy(update={"project_observations": observations}),
            }
        ),
        validated_at=NOW,
    )
    env.reports.append(report)
    return report


def _collector(env: Env, **kwargs: object) -> AutomaticLearningCollector:
    return AutomaticLearningCollector(
        env.store_root,
        env.repository_id,
        lambda: env.project,
        clock=lambda: NOW,
        **kwargs,  # type: ignore[arg-type]
    )


def _accepted_store(
    env: Env,
    queue: FakeQueue,
    report: Artifact,
    collector: AutomaticLearningCollector | None,
) -> AcceptedArtifactStore:
    return AcceptedArtifactStore(
        env.artifacts,
        cast(MySqlRoleQueue, queue),
        report.task_id,
        cast(WorkerExecutionGuard, FakeGuard(FakeLease(queue))),
        learning_registrar=LearningWorkItemRegistrar(env.store_root, env.ownership(report.task_id)),
        learning_collector=collector,
    )


def _publish_and_register(env: Env, report: Artifact) -> None:
    """Accept without an automatic collector, leaving registered PENDING items."""
    _accepted_store(env, FakeQueue(), report, None).put(report)


def _proposal_dirs(env: Env) -> list[Path]:
    if not env.proposals_root.exists():
        return []
    return sorted(
        p for p in env.proposals_root.iterdir() if p.is_dir() and not p.name.startswith(".")
    )


def _tree(root: Path) -> dict[str, str]:
    if not root.exists():
        return {}
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _outcome_files(env: Env) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(env.store_root.glob("batch-outcomes-*.json"))}


def _work_item_ids(env: Env) -> list[str]:
    from ai_software_engineer.learning_work_items import LearningWorkItemStore

    return sorted(i.work_item_id for i in LearningWorkItemStore(env.store_root).list_items())


def test_automatic_entry_processes_registered_work_items(tmp_path: Path) -> None:
    env = _env(tmp_path)
    report = _report(env, "obs_auto")
    queue = FakeQueue()

    ref = _accepted_store(env, queue, report, _collector(env)).put(report)

    assert ref.sha256 == report.integrity.sha256
    assert len(queue.publications) == 1
    (work_item_id,) = _work_item_ids(env)
    batch = LearningBatchStore(env.store_root, read_only=True)
    assert batch.status(work_item_id) is LearningWorkItemStatus.PROCESSED
    (view,) = ProjectLearningStore(env.project).list()
    assert view.authorization is None and view.decision is None
    outcome = batch.find_outcome(work_item_id)
    assert outcome is not None and outcome.proposal_id == view.proposal.proposal_id


def test_automatic_entry_never_publishes_or_authorizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path)
    selections = (
        env.team_root / "knowledge" / "selection.json",
        env.project.root / "knowledge" / "selection.json",
    )

    def snapshot() -> tuple[bytes | None, ...]:
        return tuple(path.read_bytes() if path.exists() else None for path in selections)

    authority_calls: list[object] = []

    def forbidden(self: ProjectLearningStore, *args: object, **kwargs: object) -> object:
        authority_calls.append(args)
        raise AssertionError("automatic collection must not decide")

    monkeypatch.setattr(ProjectLearningStore, "decide", forbidden)
    before = snapshot()
    report = _report(env, "obs_a", "obs_b")
    _accepted_store(env, FakeQueue(), report, _collector(env)).put(report)

    directories = _proposal_dirs(env)
    assert len(directories) == 2
    for directory in directories:
        assert sorted(p.name for p in directory.iterdir()) == ["proposal.json"]
        assert not (directory / "authorization.json").exists()
        assert not (directory / "decision.json").exists()
    assert snapshot() == before
    assert authority_calls == []


def test_explicit_then_automatic_same_proposal_id(tmp_path: Path) -> None:
    env = _env(tmp_path)
    report = _report(env, "obs_explicit")
    _publish_and_register(env, report)
    (explicit,) = ProjectLearningStore(env.project).collect(collected_at=NOW)
    before = _tree(env.proposals_root)

    result = _collector(env).trigger()

    assert result.status is LearningAutoCollectionStatus.PROCESSED
    assert result.processed_count == 1
    assert len(_proposal_dirs(env)) == 1
    (work_item_id,) = _work_item_ids(env)
    outcome = LearningBatchStore(env.store_root, read_only=True).find_outcome(work_item_id)
    assert outcome is not None
    assert outcome.proposal_id == explicit.proposal.proposal_id
    assert outcome.proposal_sha256 == explicit.proposal.proposal_sha256
    assert _tree(env.proposals_root) == before


def test_automatic_then_explicit_same_proposal_id(tmp_path: Path) -> None:
    env = _env(tmp_path)
    report = _report(env, "obs_auto_first")
    _accepted_store(env, FakeQueue(), report, _collector(env)).put(report)
    (directory,) = _proposal_dirs(env)
    first = (directory / "proposal.json").read_bytes()

    (explicit,) = ProjectLearningStore(env.project).collect(collected_at=NOW + timedelta(days=3))

    assert explicit.proposal.proposal_id == directory.name
    assert _proposal_dirs(env) == [directory]
    assert (directory / "proposal.json").read_bytes() == first


def test_interleaved_explicit_and_automatic_unique_proposal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path)
    report = _report(env, "obs_race")
    _publish_and_register(env, report)
    barrier = threading.Barrier(2, timeout=30)
    real_rename = os.rename

    def gated(src: str | Path, dst: str | Path, *args: object, **kwargs: object) -> None:
        if Path(src).name.startswith(".learning_proposal_") and Path(dst).name.startswith(
            "learning_proposal_"
        ):
            barrier.wait()  # Both publishers staged; neither has published yet.
        real_rename(src, dst, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "rename", gated)
    errors: list[BaseException] = []
    explicit_ids: list[str] = []
    results: list[LearningAutoCollectionResult] = []

    def explicit() -> None:
        try:
            views = ProjectLearningStore(env.project).collect(collected_at=NOW)
            explicit_ids.extend(view.proposal.proposal_id for view in views)
        except BaseException as error:
            errors.append(error)

    def automatic() -> None:
        try:
            results.append(_collector(env).trigger())
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=explicit), threading.Thread(target=automatic)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == []
    (result,) = results
    assert result.status is LearningAutoCollectionStatus.PROCESSED
    assert result.processed_count == 1 and result.failed_count == 0
    (directory,) = _proposal_dirs(env)
    assert (directory / "proposal.json").is_file()
    assert [p.name for p in env.proposals_root.iterdir()] == [directory.name]
    (work_item_id,) = _work_item_ids(env)
    outcome = LearningBatchStore(env.store_root, read_only=True).find_outcome(work_item_id)
    assert outcome is not None
    assert explicit_ids == [directory.name] == [outcome.proposal_id]


@pytest.mark.parametrize("action", (LearningDecisionAction.APPROVE, LearningDecisionAction.REJECT))
def test_approved_proposal_not_overwritten_by_automatic_or_explicit(
    tmp_path: Path, action: LearningDecisionAction
) -> None:
    env = _env(tmp_path)
    report = _report(env, "obs_decided")
    _publish_and_register(env, report)
    store = ProjectLearningStore(env.project)
    (view,) = store.collect(collected_at=NOW)
    store.decide(
        view.proposal.proposal_id,
        DecideLearningProposal(
            proposal_sha256=view.proposal.proposal_sha256,
            action=action,
            target=LearningTarget.KNOWLEDGE,
            operator_id="owner",
            rationale="Human decision on scoped background.",
        ),
        decided_at=NOW,
    )
    directory = env.proposals_root / view.proposal.proposal_id
    names = ("proposal.json", "authorization.json", "decision.json")
    hashes = {name: hashlib.sha256((directory / name).read_bytes()).hexdigest() for name in names}

    result = _collector(env).trigger()
    store.collect(collected_at=NOW + timedelta(days=1))

    assert result.status is LearningAutoCollectionStatus.PROCESSED
    assert result.failed_count == 0
    assert {
        name: hashlib.sha256((directory / name).read_bytes()).hexdigest() for name in names
    } == hashes
    assert _proposal_dirs(env) == [directory]


def test_repeated_automatic_trigger_no_duplicate_proposals(tmp_path: Path) -> None:
    env = _env(tmp_path)
    report = _report(env, "obs_1", "obs_2", "obs_3")
    _accepted_store(env, FakeQueue(), report, _collector(env)).put(report)
    proposals = _tree(env.proposals_root)
    outcomes = _outcome_files(env)
    assert len(_proposal_dirs(env)) == 3 and len(outcomes) == 3

    collector = _collector(env)
    for _ in range(3):
        replay = collector.trigger()
        assert replay.status is LearningAutoCollectionStatus.PROCESSED
        assert replay.processed_count == 0 and replay.failed_count == 0

    assert _tree(env.proposals_root) == proposals
    assert _outcome_files(env) == outcomes


def test_restart_and_concurrent_trigger_idempotent(tmp_path: Path) -> None:
    env = _env(tmp_path)
    report = _report(env, "obs_r1", "obs_r2")
    _publish_and_register(env, report)
    lock_path = env.store_root.parent / AUTO_COLLECTION_LOCK_NAME
    before = _tree(env.store_root.parent)

    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        busy = _collector(env).trigger()
        assert busy.status is LearningAutoCollectionStatus.BUSY
        assert _tree(env.store_root) == {
            k.removeprefix("learning-collection/"): v
            for k, v in before.items()
            if k.startswith("learning-collection/")
        }
        assert _proposal_dirs(env) == []
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)

    barrier = threading.Barrier(4, timeout=30)
    results: list[LearningAutoCollectionResult] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            barrier.wait()
            results.append(_collector(env).trigger())
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == []
    assert {r.status for r in results} <= {
        LearningAutoCollectionStatus.PROCESSED,
        LearningAutoCollectionStatus.BUSY,
    }
    assert sum(r.processed_count for r in results) == 2
    assert all(r.failed_count == 0 for r in results)
    proposals = _tree(env.proposals_root)
    outcomes = _outcome_files(env)

    restarted = AutomaticLearningCollector(
        env.store_root, env.repository_id, lambda: env.project, clock=lambda: NOW
    ).trigger()

    assert restarted.status is LearningAutoCollectionStatus.PROCESSED
    assert restarted.processed_count == 0
    assert len(_proposal_dirs(env)) == 2
    assert len(outcomes) == len(_work_item_ids(env)) == 2
    assert _tree(env.proposals_root) == proposals
    assert _outcome_files(env) == outcomes


def test_automatic_entry_does_not_retry_failed_items(tmp_path: Path) -> None:
    env = _env(tmp_path)
    report = _report(env, "obs_failed")
    _publish_and_register(env, report)
    (work_item_id,) = _work_item_ids(env)
    path = env.artifacts_root / f"{report.artifact_id}.json"
    saved = path.read_bytes()
    path.unlink()

    first = _collector(env).trigger()
    assert first.failed_count == 1
    batch = LearningBatchStore(env.store_root, read_only=True)
    history = batch.failures(work_item_id)
    assert len(history) == 1
    path.write_bytes(saved)

    for _ in range(3):
        replay = _collector(env).trigger()
        assert replay.processed_count == 0 and replay.failed_count == 0

    assert batch.status(work_item_id) is LearningWorkItemStatus.FAILED
    assert batch.failures(work_item_id) == history
    assert _proposal_dirs(env) == []


@pytest.mark.parametrize(
    ("error", "reason", "batch_code"),
    (
        (
            LearningBatchError(LearningBatchErrorCode.CURSOR_CORRUPT),
            LearningAutoCollectionReason.BATCH_ERROR,
            LearningBatchErrorCode.CURSOR_CORRUPT,
        ),
        (OSError("disk unavailable"), LearningAutoCollectionReason.STORE_ERROR, None),
    ),
)
def test_automatic_entry_failure_does_not_affect_acceptance(
    tmp_path: Path,
    error: Exception,
    reason: LearningAutoCollectionReason,
    batch_code: LearningBatchErrorCode | None,
) -> None:
    baseline_env = _env(tmp_path / "baseline")
    baseline_report = _report(baseline_env, "obs_fail")
    baseline_queue = FakeQueue()
    expected = _accepted_store(baseline_env, baseline_queue, baseline_report, None).put(
        baseline_report
    )

    env = _env(tmp_path / "failing")
    report = _report(env, "obs_fail")

    def boom(project: ProjectWorkspace, **kwargs: object) -> object:
        raise error

    collector = _collector(env, process_batch=boom)
    queue = FakeQueue()
    ref = _accepted_store(env, queue, report, collector).put(report)

    assert (ref.artifact_id, ref.task_id, ref.kind, ref.sha256) == (
        expected.artifact_id,
        expected.task_id,
        expected.kind,
        expected.sha256,
    )
    assert ref.path.relative_to(env.artifacts_root) == expected.path.relative_to(
        baseline_env.artifacts_root
    )
    assert [p.receipt for p in queue.publications] == [
        p.receipt for p in baseline_queue.publications
    ]
    assert [p.checkpoint_sequence for p in queue.publications] == [0]
    (failure,) = collector.list_failures()
    assert failure.reason_code is reason
    assert failure.batch_error_code is batch_code
    assert len(failure.detail) <= DETAIL_LIMIT
    # Registration still ran exactly as without a collector; nothing was processed.
    (work_item_id,) = _work_item_ids(env)
    assert len(_work_item_ids(baseline_env)) == 1
    assert (
        LearningBatchStore(env.store_root, read_only=True).status(work_item_id)
        is LearningWorkItemStatus.PENDING
    )

    class ExplodingCollector(AutomaticLearningCollector):
        def trigger(self) -> LearningAutoCollectionResult:
            raise RuntimeError("collector exploded")

    exploding = ExplodingCollector(env.store_root, env.repository_id, lambda: env.project)
    second = _report(env, "obs_fail_two")
    assert _accepted_store(env, queue, second, exploding).put(second).sha256 == (
        second.integrity.sha256
    )


def test_automatic_entry_failure_reason_redacted(tmp_path: Path) -> None:
    env = _env(tmp_path)
    report = _report(env, "obs_secret")
    _publish_and_register(env, report)
    secret_value = secrets.token_hex(24)

    def boom(project: ProjectWorkspace, **kwargs: object) -> object:
        raise RuntimeError(f"provider failed token={secret_value} " + "x" * 4000)

    collector = _collector(env, process_batch=boom)
    first = collector.trigger()
    second = collector.trigger()

    assert first.status is LearningAutoCollectionStatus.FAILED
    assert first.failure is not None and first.failure == second.failure
    (failure,) = collector.list_failures()
    assert failure.reason_code is LearningAutoCollectionReason.UNEXPECTED_ERROR
    assert failure.detail.startswith("RuntimeError")
    assert secret_value not in failure.detail
    assert len(failure.detail) <= DETAIL_LIMIT
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(failure.to_wire())
    for path in env.store_root.parent.rglob("*"):
        if path.is_file():
            assert secret_value not in path.read_text(encoding="utf-8", errors="replace")
    assert _proposal_dirs(env) == []
