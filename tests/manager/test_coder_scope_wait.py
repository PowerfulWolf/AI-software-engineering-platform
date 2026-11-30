"""A stalled Coder continuation wait exposes and consumes an exact scope approval."""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from ai_software_engineer.artifacts import artifact_digest, seal_artifact
from ai_software_engineer.domain import AgentRole, TaskStatus
from ai_software_engineer.domain.artifact import CoderProgressArtifact
from ai_software_engineer.domain.continuation import task_intent_sha256
from ai_software_engineer.domain.delivery_disposition import (
    DeliveryFailureFacts,
    decide_delivery_disposition,
)
from ai_software_engineer.domain.delivery_resolution import (
    DeliveryResolutionKind,
    ResolveDeliveryWait,
)
from ai_software_engineer.manager.coder_scope_grants import (
    task_coder_scope_floor,
    task_coder_scope_paths,
)
from ai_software_engineer.manager.delivery_wait import DeliveryWaitRejected
from ai_software_engineer.orchestration.retry import CODER_STALL_WAIT_REASON
from ai_software_engineer.orchestration.state_machine import build_event
from ai_software_engineer.redaction import redact_text
from ai_software_engineer.work_queue.execution_store import AcceptedRoleArtifact
from ai_software_engineer.work_queue.models import QueueArtifactReceipt, QueuedWorkItem
from tests.domain.factories import NOW, make_coder_progress_artifact
from tests.manager.test_delivery_wait import WaitQueue, service
from tests.orchestration.test_native_continuation import Fixture, Guard

PROGRESS_ID = "art_progress_stalled"


class _Artifacts:
    def __init__(self, artifact: CoderProgressArtifact) -> None:
        self.artifact = artifact

    def get(self, artifact_id: str) -> CoderProgressArtifact:
        assert artifact_id == self.artifact.artifact_id
        return self.artifact


@pytest.fixture
def native(tmp_path: Path) -> Iterator[Fixture]:
    descriptor = os.open(tmp_path / "owner.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fixture = Fixture(tmp_path, Guard(descriptor))
    try:
        yield fixture
    finally:
        fixture.repository.close()
        os.close(descriptor)


def _stalled(
    native: Fixture, *, reason: str = "coder_requested_continuation"
) -> tuple[WaitQueue, CoderProgressArtifact]:
    queue = WaitQueue(native)
    task = native.repository.get(native.task.id)
    source = native.request.source_revision
    template = make_coder_progress_artifact()
    progress = seal_artifact(
        template.model_copy(
            update={
                "artifact_id": PROGRESS_ID,
                "task_id": task.id,
                "source_revision": source,
                "content": template.content.model_copy(
                    update={
                        "checkpoint_sequence": 4,
                        "next_actions": (
                            "SCOPE_REQUEST: docs/extra.md, src/already_allowed.py - "
                            "The remaining step edits an operations document",
                        ),
                    }
                ),
            }
        ),
        validated_at=NOW,
    )
    assert isinstance(progress, CoderProgressArtifact)
    checkpoint = queue.item.checkpoint_sequence
    # The stalled run publishes its own continuation request after it was claimed.
    native.repository.append_event(
        build_event(
            task,
            TaskStatus.CONTINUE_REQUIRED,
            event_id="evt_native_stalled_continuation",
            reason=reason,
            source_revision=source,
            artifact_ids=(PROGRESS_ID,),
            occurred_at=task.updated_at + timedelta(seconds=1),
        )
    )
    facts = DeliveryFailureFacts(
        task_id=task.id,
        work_item_id=queue.item.id,
        role=AgentRole.CODER,
        classification="ENGINEERING_AUTHORIZATION",
        source_revision=source,
        task_intent_sha256=task_intent_sha256(task),
        checkpoint_sequence=checkpoint,
        budget_available=True,
        evidence_ids=(PROGRESS_ID,),
    )
    disposition = decide_delivery_disposition(facts).model_copy(
        update={"detail": redact_text(CODER_STALL_WAIT_REASON).text}
    )
    queue.item = QueuedWorkItem.model_validate(
        {
            **queue.item.to_wire(),
            "wait_disposition": disposition.to_wire(),
            "wait_reason": disposition.reason,
        }
    )
    queue.accepted_artifacts = (
        AcceptedRoleArtifact(
            task_id=task.id,
            work_item_id=queue.item.id,
            lease_id=queue.original.lease.id,
            dispatch_sequence=0,
            checkpoint_sequence=checkpoint,
            run_id=native.request.run_id,
            context_manifest_id=native.request.context_manifest_id,
            source_revision=source,
            receipt=QueueArtifactReceipt(artifact_id=PROGRESS_ID, sha256=artifact_digest(progress)),
        ),
    )
    return queue, progress


def test_stalled_wait_offers_and_consumes_exact_scope_grant(
    native: Fixture, tmp_path: Path
) -> None:
    queue, progress = _stalled(native)
    root = tmp_path / "sidecar/state"
    entry = service(native, queue, root)
    entry.artifacts = _Artifacts(progress)  # type: ignore[assignment]
    before = native.repository.get(native.task.id)

    proof = entry.inspect(queue.command())
    assert proof.permitted_resolutions == (DeliveryResolutionKind.APPROVE_CODER_SCOPE,)
    assert proof.task_revision == proof.checkpoint_sequence + 1
    request = proof.coder_scope_request
    assert request is not None
    # Already-allowed paths are filtered; only the exact missing file is requested.
    assert request.requested_paths == ("docs/extra.md",)
    assert request.progress_checkpoint_sequence == 4
    assert "docs/extra.md" in proof.next_action

    command = queue.command()
    resolution = entry.resolve(
        ResolveDeliveryWait(
            **command.model_dump(),
            resolution_kind=DeliveryResolutionKind.APPROVE_CODER_SCOPE,
            proof_sha256=proof.proof_sha256,
            submitted_at=proof.inspected_at + timedelta(seconds=1),
        )
    )
    assert queue.consumed == [resolution]
    assert resolution.coder_scope_request == request
    assert resolution.task_revision == command.expected_checkpoint_sequence + 1
    # The frozen Task (and its intent) is untouched; only a grant record is added.
    after = native.repository.get(native.task.id)
    assert after == before and task_intent_sha256(after) == task_intent_sha256(before)
    assert task_coder_scope_paths(root, after) == ("docs/extra.md",)
    assert task_coder_scope_floor(root, after) == 4


def test_other_drift_after_the_waited_checkpoint_is_still_rejected(
    native: Fixture, tmp_path: Path
) -> None:
    queue, progress = _stalled(native, reason="coder_progress_recovered")
    entry = service(native, queue, tmp_path / "sidecar/state")
    entry.artifacts = _Artifacts(progress)  # type: ignore[assignment]
    # Any other event after the waited checkpoint is real drift, not the stall shape.
    with pytest.raises(DeliveryWaitRejected, match="checkpoint"):
        entry.inspect(queue.command())
