"""Recognize the one exact Task revision a stalled Coder continuation wait trails.

The stall guard (``RetryingOrchestrator``) parks a Coder continuation only after the
claimed run published its progress checkpoint: the run's own
``IMPLEMENTING -> CONTINUE_REQUIRED`` event advances the Task revision by one while
the claimed WorkItem (and therefore the wait facts) still carry the revision the run
started from. Every other wait binds the current revision exactly. This module
admits only that single, self-describing successor event, never any other drift.
"""

from __future__ import annotations

from collections.abc import Sequence

from ai_software_engineer.domain import AgentRole, StateEvent, TaskStatus
from ai_software_engineer.domain.delivery_disposition import DeliveryDisposition
from ai_software_engineer.orchestration.retry import CODER_STALL_WAIT_REASON
from ai_software_engineer.redaction import redact_text

STALLED_CONTINUATION_EVENT_REASON = "coder_requested_continuation"


def is_stalled_continuation_wait(disposition: DeliveryDisposition | None) -> bool:
    """True only for the platform-written Coder stall wait."""
    if disposition is None:
        return False
    facts = disposition.facts
    return (
        facts.role is AgentRole.CODER
        and facts.classification == "ENGINEERING_AUTHORIZATION"
        and disposition.detail == redact_text(CODER_STALL_WAIT_REASON).text
    )


def stalled_continuation_revision(
    disposition: DeliveryDisposition | None,
    *,
    item_attempt: int,
    task_status: TaskStatus,
    task_attempts: int,
    events: Sequence[StateEvent],
) -> int | None:
    """Return the exact current revision the stall wait may trail, else None.

    The only accepted shape: the wait checkpoint is ``N``, the Task has exactly
    ``N + 1`` events, and event ``N + 1`` is this run's own continuation request
    carrying the waited progress Artifact at the waited source revision.
    """
    if not is_stalled_continuation_wait(disposition):
        return None
    assert disposition is not None
    facts = disposition.facts
    if (
        task_status is not TaskStatus.CONTINUE_REQUIRED
        or item_attempt != task_attempts
        or len(events) != facts.checkpoint_sequence + 1
        or not facts.evidence_ids
    ):
        return None
    last = events[-1]
    if (
        last.task_id != facts.task_id
        or last.from_status is not TaskStatus.IMPLEMENTING
        or last.to_status is not TaskStatus.CONTINUE_REQUIRED
        or last.reason != STALLED_CONTINUATION_EVENT_REASON
        or last.attempt != item_attempt
        or last.source_revision != facts.source_revision
        or not set(facts.evidence_ids).issubset(last.artifact_ids)
    ):
        return None
    return len(events)


__all__ = [
    "STALLED_CONTINUATION_EVENT_REASON",
    "is_stalled_continuation_wait",
    "stalled_continuation_revision",
]
