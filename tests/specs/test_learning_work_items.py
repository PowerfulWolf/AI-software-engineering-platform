"""Learning collection work items are registered only after real acceptance."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

from ai_software_engineer.artifacts import FileArtifactStore, seal_artifact
from ai_software_engineer.artifacts.ports import ArtifactRef
from ai_software_engineer.domain import Artifact
from ai_software_engineer.domain.artifact import ProjectObservation
from ai_software_engineer.knowledge.store import KnowledgeRecordStore
from ai_software_engineer.learning_events import LearningCollectionEvent, TaskOwnership
from ai_software_engineer.learning_work_items import (
    WORK_ITEMS_NAMESPACE,
    LearningCollectionWorkItem,
    LearningRegistrationReason,
    LearningWorkItemRegistrar,
    LearningWorkItemStore,
    WorkItemPutOutcome,
    reconcile_learning_work_items,
)
from ai_software_engineer.work_queue.execution_store import AcceptedRoleArtifact, MySqlRoleQueue
from ai_software_engineer.work_queue.models import QueueArtifactReceipt
from ai_software_engineer.work_queue.ports import QueueConflict
from ai_software_engineer.work_queue.worker import AcceptedArtifactStore, WorkerExecutionGuard
from tests.domain.factories import (
    make_coder_progress_artifact,
    make_implementation_artifact,
    make_plan_artifact,
    make_qa_artifact,
    make_review_artifact,
)

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
TASK_ID = "task_domain_001"
OWNERSHIP = TaskOwnership(
    team_id="team_ai",
    project_id="project_payments",
    repository_id="repository_payments",
    task_id=TASK_ID,
)


class FakeQueue:
    """Duck-typed accepted-publication view of MySqlRoleQueue."""

    def __init__(self, *, admitted: bool = True) -> None:
        self.admitted = admitted
        self.publications: list[AcceptedRoleArtifact] = []
        self.rejected: set[str] = set()
        self.rejected_static: set[str] = set()

    def admission(self, task_id: str) -> object | None:
        return object() if self.admitted and task_id == TASK_ID else None

    def accepted(self, task_id: str) -> tuple[AcceptedRoleArtifact, ...]:
        return tuple(p for p in self.publications if p.task_id == task_id)

    def rejected_output_artifact_ids(self, task_id: str) -> frozenset[str]:
        return frozenset(self.rejected)

    def rejected_static_qa_artifact_ids(self, task_id: str) -> frozenset[str]:
        return frozenset(self.rejected_static)

    def publish(self, artifact: Artifact, *, sha256: str | None = None) -> None:
        self.publications.append(
            AcceptedRoleArtifact(
                task_id=artifact.task_id,
                work_item_id=f"work_{artifact.artifact_id.replace('art_', '')}",
                lease_id="lease_fake_001",
                dispatch_sequence=0,
                checkpoint_sequence=len(self.publications),
                run_id=artifact.producer.run_id,
                context_manifest_id="ctx_" + "c" * 64,
                source_revision=artifact.source_revision,
                receipt=QueueArtifactReceipt(
                    artifact_id=artifact.artifact_id,
                    sha256=sha256 or artifact.integrity.sha256,
                ),
            )
        )


class FakeLease:
    def __init__(self, queue: FakeQueue, *, reject: bool = False) -> None:
        self.queue, self.reject = queue, reject

    def accept(self, store: FileArtifactStore, artifact: Artifact) -> ArtifactRef:
        if self.reject:
            raise QueueConflict("publication rejected by owner fence")
        ref = store.put(artifact)
        self.queue.publish(artifact)
        return ref


class FakeGuard:
    def __init__(self, lease: FakeLease) -> None:
        self.lease = lease

    def check(self) -> None:
        return None


class FailingItemStore(LearningWorkItemStore):
    def put_item(self, item: LearningCollectionWorkItem) -> WorkItemPutOutcome:
        raise OSError(f"disk unavailable token={secrets.token_hex(16)}")


class ExplodingRegistrar(LearningWorkItemRegistrar):
    def register_accepted(self, *args: object, **kwargs: object) -> object:  # type: ignore[override]
        raise RuntimeError("registrar exploded")


def _observation(artifact: Artifact, observation_id: str) -> ProjectObservation:
    return ProjectObservation(
        observation_id=observation_id,
        title=f"Observation {observation_id}",
        fact="Refunds use the original payment ID.",
        applicability="Refund processing in this repository.",
        evidence_ids=(artifact.evidence[0].evidence_id,),
    )


def _with_observations(artifact: Artifact, *ids: str) -> Artifact:
    content = artifact.content.model_copy(
        update={"project_observations": tuple(_observation(artifact, i) for i in ids)}
    )
    return seal_artifact(artifact.model_copy(update={"content": content}), validated_at=NOW)


def _event(artifact: Artifact, observation_id: str) -> LearningCollectionEvent:
    return LearningCollectionEvent.create(
        team_id=OWNERSHIP.team_id,
        project_id=OWNERSHIP.project_id,
        repository_id=OWNERSHIP.repository_id,
        task_id=artifact.task_id,
        run_id=artifact.producer.run_id,
        role=artifact.producer.role.value,
        artifact_id=artifact.artifact_id,
        artifact_sha256=artifact.integrity.sha256,
        source_revision=artifact.source_revision,
        observation_id=observation_id,
    )


def _artifacts(tmp_path: Path) -> FileArtifactStore:
    store = FileArtifactStore(tmp_path / "artifacts")
    store.put(seal_artifact(make_plan_artifact(), validated_at=NOW))
    store.put(seal_artifact(make_implementation_artifact(), validated_at=NOW))
    return store


def _accepted_store(
    artifacts: FileArtifactStore,
    queue: FakeQueue,
    registrar: LearningWorkItemRegistrar | None,
    *,
    reject: bool = False,
) -> AcceptedArtifactStore:
    return AcceptedArtifactStore(
        artifacts,
        cast(MySqlRoleQueue, queue),
        TASK_ID,
        cast(WorkerExecutionGuard, FakeGuard(FakeLease(queue, reject=reject))),
        learning_registrar=registrar,
    )


def _root(tmp_path: Path) -> Path:
    return tmp_path / "state" / "learning-collection"


def _item_files(root: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(root.glob(f"{WORK_ITEMS_NAMESPACE}-*.json"))}


def test_registration_after_acceptance_creates_one_item_per_observation(tmp_path: Path) -> None:
    artifacts, queue = _artifacts(tmp_path), FakeQueue()
    registrar = LearningWorkItemRegistrar(_root(tmp_path), OWNERSHIP)
    report = _with_observations(make_qa_artifact(), "obs_one", "obs_two", "obs_three")

    ref = _accepted_store(artifacts, queue, registrar).put(report)

    assert ref.sha256 == report.integrity.sha256
    assert len(queue.publications) == 1
    items = {i.work_item_id: i for i in LearningWorkItemStore(_root(tmp_path)).list_items()}
    assert len(items) == 3
    for observation_id in ("obs_one", "obs_two", "obs_three"):
        expected = _event(report, observation_id)
        item = items[expected.event_id]
        assert item.work_item_id == item.event.event_id == expected.event_id
        assert item.event == expected
        assert item.event.artifact_id == report.artifact_id
        assert item.event.artifact_sha256 == report.integrity.sha256
        assert item.event.run_id == report.producer.run_id
        assert item.event.source_revision == report.source_revision
        assert item.event.observation_id == observation_id
        assert item.event.role == "qa"


def test_no_registration_without_observations_or_acceptance(tmp_path: Path) -> None:
    root = _root(tmp_path)
    artifacts, queue = _artifacts(tmp_path), FakeQueue()
    registrar = LearningWorkItemRegistrar(root, OWNERSHIP)

    _accepted_store(artifacts, queue, registrar).put(
        seal_artifact(make_qa_artifact(), validated_at=NOW)
    )
    progress = make_coder_progress_artifact()
    _accepted_store(artifacts, queue, registrar).put(seal_artifact(progress, validated_at=NOW))
    assert len(queue.publications) == 2

    rejected = _with_observations(make_review_artifact(), "obs_rejected")
    with pytest.raises(QueueConflict):
        _accepted_store(artifacts, queue, registrar, reject=True).put(rejected)
    assert len(queue.publications) == 2

    if root.exists():
        store = LearningWorkItemStore(root)
        assert store.list_items() == ()
        assert store.list_failures() == ()


def test_repeated_acceptance_does_not_duplicate_items(tmp_path: Path) -> None:
    root = _root(tmp_path)
    artifacts, queue = _artifacts(tmp_path), FakeQueue()
    registrar = LearningWorkItemRegistrar(root, OWNERSHIP)
    report = _with_observations(make_qa_artifact(), "obs_one", "obs_two")
    accepted = _accepted_store(artifacts, queue, registrar)

    accepted.put(report)
    before = _item_files(root)
    assert len(before) == 2
    accepted.put(report)
    ref = ArtifactRef(
        artifact_id=report.artifact_id,
        task_id=report.task_id,
        kind=report.kind,
        sha256=report.integrity.sha256,
        path=tmp_path,
    )
    result = registrar.register_accepted(report, ref, report.producer.run_id)

    assert result.registered == ()
    assert len(result.existing) == 2
    assert result.failures == ()
    assert _item_files(root) == before
    assert len(LearningWorkItemStore(root).list_items()) == 2


def test_conflicting_registration_is_rejected(tmp_path: Path) -> None:
    root = _root(tmp_path)
    report = _with_observations(make_qa_artifact(), "obs_one")
    target = _event(report, "obs_one")
    other = LearningCollectionWorkItem.from_event(_event(report, "obs_other"))
    KnowledgeRecordStore(root).put(WORK_ITEMS_NAMESPACE, target.event_id, other)
    before = _item_files(root)
    assert len(before) == 1

    registrar = LearningWorkItemRegistrar(root, OWNERSHIP)
    receipt = QueueArtifactReceipt(artifact_id=report.artifact_id, sha256=report.integrity.sha256)
    result = registrar.register_accepted(report, receipt, report.producer.run_id)

    assert result.registered == () and result.existing == ()
    assert [f.reason_code for f in result.failures] == [LearningRegistrationReason.CONFLICT]
    assert result.failures[0].observation_id == "obs_one"
    store = LearningWorkItemStore(root)
    assert [f.reason_code for f in store.list_failures()] == [LearningRegistrationReason.CONFLICT]
    assert store.put_item(LearningCollectionWorkItem.from_event(target)) is (
        WorkItemPutOutcome.CONFLICT
    )
    assert _item_files(root) == before
    assert store.find_item(target.event_id) == other


def test_reconcile_backfills_missing_items_after_interruption(tmp_path: Path) -> None:
    root = _root(tmp_path)
    artifacts, queue = _artifacts(tmp_path), FakeQueue()
    qa = _with_observations(make_qa_artifact(), "obs_one", "obs_two")
    review = _with_observations(make_review_artifact(), "obs_review")
    accepted = _accepted_store(artifacts, queue, None)  # interrupted before registration
    accepted.put(qa)
    accepted.put(review)
    assert not root.exists()

    store = LearningWorkItemStore(root)
    result = reconcile_learning_work_items(
        store, ownership=OWNERSHIP, queue=queue, artifacts=artifacts
    )

    expected = {
        _event(qa, "obs_one").event_id,
        _event(qa, "obs_two").event_id,
        _event(review, "obs_review").event_id,
    }
    assert set(result.registered) == expected
    assert result.existing == () and result.skipped == ()
    assert {i.work_item_id for i in store.list_items()} == expected


def test_reconcile_is_idempotent(tmp_path: Path) -> None:
    root = _root(tmp_path)
    artifacts, queue = _artifacts(tmp_path), FakeQueue()
    qa = _with_observations(make_qa_artifact(), "obs_one", "obs_two")
    _accepted_store(artifacts, queue, None).put(qa)
    store = LearningWorkItemStore(root)
    first = reconcile_learning_work_items(
        store, ownership=OWNERSHIP, queue=queue, artifacts=artifacts
    )
    before = _item_files(root)

    second = reconcile_learning_work_items(
        store, ownership=OWNERSHIP, queue=queue, artifacts=artifacts
    )
    third = reconcile_learning_work_items(
        store, ownership=OWNERSHIP, queue=queue, artifacts=artifacts
    )

    assert len(first.registered) == 2
    assert second.registered == () == third.registered
    assert set(second.existing) == set(first.registered) == set(third.existing)
    assert _item_files(root) == before
    assert store.list_failures() == ()


def test_reconcile_skips_unaccepted_or_tampered_reports(tmp_path: Path) -> None:
    root = _root(tmp_path)
    artifacts, queue = _artifacts(tmp_path), FakeQueue()
    qa = _with_observations(make_qa_artifact(), "obs_retired")
    review = _with_observations(make_review_artifact(), "obs_tampered")
    artifacts.put(qa)
    artifacts.put(review)
    queue.publish(qa)
    queue.rejected.add(qa.artifact_id)  # retired by a consumed rejection decision
    queue.publish(review, sha256="d" * 64)  # publication digest differs from artifact

    store = LearningWorkItemStore(root)
    result = reconcile_learning_work_items(
        store, ownership=OWNERSHIP, queue=queue, artifacts=artifacts
    )

    assert result.registered == () and result.existing == ()
    reasons = {skip.artifact_id: skip.reason for skip in result.skipped}
    assert reasons == {
        qa.artifact_id: "RETIRED",
        review.artifact_id: LearningRegistrationReason.DIGEST_MISMATCH,
    }
    assert store.list_items() == ()
    failures = store.list_failures()
    assert [(f.artifact_id, f.reason_code) for f in failures] == [
        (review.artifact_id, LearningRegistrationReason.DIGEST_MISMATCH)
    ]

    queue.admitted = False
    empty = reconcile_learning_work_items(
        store, ownership=OWNERSHIP, queue=queue, artifacts=artifacts
    )
    assert empty.registered == () and empty.existing == () and empty.skipped == ()


def test_registration_failure_does_not_block_acceptance(tmp_path: Path) -> None:
    root = _root(tmp_path)
    artifacts, queue = _artifacts(tmp_path), FakeQueue()
    qa = _with_observations(make_qa_artifact(), "obs_one", "obs_two")

    failing = LearningWorkItemRegistrar(root, OWNERSHIP, store=FailingItemStore(root))
    ref = _accepted_store(artifacts, queue, failing).put(qa)
    assert ref == artifacts.put(qa)
    assert [p.receipt.artifact_id for p in queue.publications] == [qa.artifact_id]
    store = LearningWorkItemStore(root)
    assert store.list_items() == ()
    failures = store.list_failures()
    assert {f.reason_code for f in failures} == {LearningRegistrationReason.STORE_ERROR}
    assert {f.observation_id for f in failures} == {"obs_one", "obs_two"}
    for failure in failures:
        assert "OSError" in failure.detail
        assert "token=" not in failure.detail or "[REDACTED" in failure.detail.upper()
        assert len(failure.detail) <= 512

    review = _with_observations(make_review_artifact(), "obs_scope")
    foreign = OWNERSHIP.model_copy(update={"task_id": "task_other_001"})
    mismatched = LearningWorkItemRegistrar(root, foreign)
    review_ref = _accepted_store(artifacts, queue, mismatched).put(review)
    assert review_ref.sha256 == review.integrity.sha256
    assert len(queue.publications) == 2
    assert LearningRegistrationReason.SCOPE_MISMATCH in {
        f.reason_code for f in store.list_failures()
    }
    assert store.list_items() == ()

    exploding = ExplodingRegistrar(root, OWNERSHIP)
    progress = seal_artifact(make_coder_progress_artifact(), validated_at=NOW)
    progress_ref = _accepted_store(artifacts, queue, exploding).put(progress)
    assert progress_ref.sha256 == progress.integrity.sha256

    repaired = reconcile_learning_work_items(
        store, ownership=OWNERSHIP, queue=queue, artifacts=artifacts
    )
    assert set(repaired.registered) == {
        _event(qa, "obs_one").event_id,
        _event(qa, "obs_two").event_id,
        _event(review, "obs_scope").event_id,
    }
    assert len(store.list_items()) == 3


def test_optional_registrar_is_absent_for_invalid_scope(tmp_path: Path) -> None:
    from ai_software_engineer.learning_work_items import optional_learning_registrar

    assert (
        optional_learning_registrar(
            tmp_path, team_id="team", project_id="project", repository_id="repo", task_id="task"
        )
        is None
    )
    registrar = optional_learning_registrar(
        tmp_path,
        team_id="team_fixture",
        project_id="project_fixture",
        repository_id="repository_fixture",
        task_id="task_fixture",
    )
    assert registrar is not None and registrar.ownership.task_id == "task_fixture"
