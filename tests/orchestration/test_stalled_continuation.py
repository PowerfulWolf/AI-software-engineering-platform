"""A stalled Coder wait may trail the Task by exactly its own continuation event."""

from datetime import UTC, datetime

from ai_software_engineer.domain.delivery_disposition import (
    DeliveryFailureFacts,
    decide_delivery_disposition,
)
from ai_software_engineer.domain.enums import AgentRole, TaskStatus
from ai_software_engineer.domain.event import StateEvent
from ai_software_engineer.orchestration.retry import CODER_STALL_WAIT_REASON
from ai_software_engineer.orchestration.stalled_continuation import (
    is_stalled_continuation_wait,
    stalled_continuation_revision,
)
from ai_software_engineer.redaction import redact_text

NOW = datetime(2026, 11, 29, tzinfo=UTC)
SOURCE = "d" * 40


def _disposition(
    *, detail: str = CODER_STALL_WAIT_REASON, classification: str = "ENGINEERING_AUTHORIZATION"
):
    facts = DeliveryFailureFacts.model_validate(
        {
            "task_id": "task_stall_001",
            "work_item_id": "work_stall_001",
            "role": AgentRole.CODER,
            "classification": classification,
            "source_revision": SOURCE,
            "task_intent_sha256": "a" * 64,
            "checkpoint_sequence": 2,
            "budget_available": True,
            "evidence_ids": ("art_progress_stall",),
        }
    )
    return decide_delivery_disposition(facts).model_copy(
        update={"detail": redact_text(detail).text}
    )


def _event(number: int, before: TaskStatus, after: TaskStatus, reason: str, **extra: object):
    return StateEvent.model_validate(
        {
            "event_id": f"evt_stall_{number:03d}",
            "task_id": "task_stall_001",
            "from_status": before,
            "to_status": after,
            "actor": AgentRole.ORCHESTRATOR,
            "attempt": extra.get("attempt", 3),
            "reason": reason,
            "artifact_ids": extra.get("artifact_ids", ("art_progress_stall",)),
            "source_revision": extra.get("source_revision", SOURCE),
            "occurred_at": NOW,
        }
    )


def _events(**last: object) -> tuple[StateEvent, ...]:
    return (
        _event(1, TaskStatus.NEW, TaskStatus.PLANNING, "task_validated", artifact_ids=()),
        _event(2, TaskStatus.QUEUED, TaskStatus.IMPLEMENTING, "coder_continuation_resumed"),
        _event(
            3,
            TaskStatus.IMPLEMENTING,
            TaskStatus.CONTINUE_REQUIRED,
            str(last.pop("reason", "coder_requested_continuation")),
            **last,
        ),
    )


def _revision(disposition=None, **overrides: object) -> int | None:
    values: dict[str, object] = {
        "item_attempt": 3,
        "task_status": TaskStatus.CONTINUE_REQUIRED,
        "task_attempts": 3,
        "events": _events(),
    }
    values.update(overrides)
    return stalled_continuation_revision(
        _disposition() if disposition is None else disposition,
        **values,  # type: ignore[arg-type]
    )


def test_exact_stall_shape_admits_one_successor_revision() -> None:
    assert is_stalled_continuation_wait(_disposition())
    assert _revision() == 3


def test_other_waits_and_drift_are_refused() -> None:
    assert not is_stalled_continuation_wait(None)
    assert not is_stalled_continuation_wait(_disposition(detail="another reason"))
    assert _revision(_disposition(classification="PLATFORM_BUG")) is None
    assert _revision(task_status=TaskStatus.IMPLEMENTING) is None
    assert _revision(task_attempts=4) is None
    assert _revision(events=_events()[:2]) is None
    assert _revision(events=(*_events(), _events()[-1])) is None
    assert _revision(events=_events(reason="coder_progress_recovered")) is None
    assert _revision(events=_events(attempt=2)) is None
    assert _revision(events=_events(source_revision="e" * 40)) is None
    assert _revision(events=_events(artifact_ids=("art_progress_other",))) is None
