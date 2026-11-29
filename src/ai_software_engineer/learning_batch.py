"""Bounded batch processing of registered Learning collection work items (L6).

The processor consumes ``LearningCollectionWorkItem`` records registered by L5 in
the sidecar ``learning-collection`` store and turns each one into a pending
``PROJECT_OBSERVATION`` proposal through
``ProjectLearningStore.propose_observation_event``. Processing facts never rewrite
L5 records; they are additional exclusive-write records in the same root:

* ``batch-outcomes`` keyed by work item ID (PROCESSED);
* ``batch-failures`` keyed by ``<work_item_id>:<attempt>`` (FAILED, append only);
* ``batch-cursors`` keyed by ``cursor-<sequence>`` (append-only checkpoints).

No record contains a timestamp, so replay is byte-identical. The module never
calls a model provider, never writes an authorization, decision or knowledge
selection. Its production entry is the L7 automatic trigger
(``learning_auto_collection.AutomaticLearningCollector``) run after report acceptance.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Final, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from ai_software_engineer.domain.model import DomainModel
from ai_software_engineer.knowledge.models import KnowledgeError, digest
from ai_software_engineer.knowledge.store import KnowledgeRecordStore
from ai_software_engineer.learning import (
    LearningError,
    LearningObservationSourceCode,
    LearningObservationSourceError,
    ProjectLearningStore,
)
from ai_software_engineer.learning_events import LearningEventId
from ai_software_engineer.learning_work_items import (
    LearningCollectionWorkItem,
    LearningWorkItemStore,
)
from ai_software_engineer.project_workspace import ProjectWorkspace
from ai_software_engineer.redaction import redact_text

OUTCOMES_NAMESPACE: Final = "batch-outcomes"
BATCH_FAILURES_NAMESPACE: Final = "batch-failures"
CURSORS_NAMESPACE: Final = "batch-cursors"
DEFAULT_BATCH_SIZE: Final = 20
MAX_BATCH_SIZE: Final = 1000
MAX_RETRY_ITEMS: Final = 1000
DETAIL_LIMIT: Final = 512

_Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
_ProposalId = Annotated[str, StringConstraints(pattern=r"^learning_proposal_[a-f0-9]{32}$")]
_Detail = Annotated[str, StringConstraints(max_length=DETAIL_LIMIT)]
_EVENT_ID_PATTERN: Final = re.compile(r"learning_event_[a-f0-9]{64}")


class LearningBatchFailureReason(StrEnum):
    """Stable, non-secret reason codes for one failed work item attempt."""

    SOURCE_MISSING = "SOURCE_MISSING"
    SOURCE_UNREADABLE = "SOURCE_UNREADABLE"
    DIGEST_MISMATCH = "DIGEST_MISMATCH"
    BINDING_MISMATCH = "BINDING_MISMATCH"
    SCOPE_MISMATCH = "SCOPE_MISMATCH"
    PROPOSAL_CONFLICT = "PROPOSAL_CONFLICT"
    STORE_ERROR = "STORE_ERROR"
    UNEXPECTED_ERROR = "UNEXPECTED_ERROR"


class LearningWorkItemStatus(StrEnum):
    PENDING = "PENDING"
    PROCESSED = "PROCESSED"
    FAILED = "FAILED"


class LearningBatchErrorCode(StrEnum):
    BATCH_SIZE = "BATCH_SIZE"
    RETRY_IDS = "RETRY_IDS"
    CURSOR_CONFLICT = "CURSOR_CONFLICT"
    CURSOR_CORRUPT = "CURSOR_CORRUPT"
    WORK_ITEMS_UNREADABLE = "WORK_ITEMS_UNREADABLE"


class LearningRetryRejectionReason(StrEnum):
    """Why an explicitly requested retry was refused without any write."""

    UNKNOWN = "UNKNOWN"
    NOT_FAILED = "NOT_FAILED"


class LearningBatchError(RuntimeError):
    """Typed whole-call failure; single-item failures are recorded, never raised."""

    def __init__(self, code: LearningBatchErrorCode | str) -> None:
        self.code = LearningBatchErrorCode(code)
        super().__init__(self.code.value)


class LearningBatchOutcome(DomainModel):
    """Immutable PROCESSED fact: one work item formed exactly this proposal."""

    schema_version: Literal["v0.1"] = "v0.1"
    kind: Literal["learning_batch_outcome"] = "learning_batch_outcome"
    work_item_id: LearningEventId
    status: Literal["PROCESSED"] = "PROCESSED"
    event_id: LearningEventId
    proposal_id: _ProposalId
    proposal_sha256: _Digest

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        if self.event_id != self.work_item_id:
            raise ValueError("Learning batch outcome event_id must equal work_item_id")
        return self


class LearningBatchFailure(DomainModel):
    """Immutable FAILED fact for one attempt; detail is redacted and bounded."""

    schema_version: Literal["v0.1"] = "v0.1"
    kind: Literal["learning_batch_failure"] = "learning_batch_failure"
    work_item_id: LearningEventId
    status: Literal["FAILED"] = "FAILED"
    attempt: Annotated[int, Field(ge=1)]
    reason_code: LearningBatchFailureReason
    detail: _Detail = ""

    @property
    def failure_key(self) -> str:
        return f"{self.work_item_id}:{self.attempt}"


class LearningBatchCursor(DomainModel):
    """Append-only cursor checkpoint chained to its predecessor digest."""

    schema_version: Literal["v0.1"] = "v0.1"
    kind: Literal["learning_batch_cursor"] = "learning_batch_cursor"
    sequence: Annotated[int, Field(ge=1)]
    after_work_item_id: LearningEventId
    previous_cursor_sha256: _Digest | None = None

    @property
    def cursor_key(self) -> str:
        return f"cursor-{self.sequence}"

    def record_sha256(self) -> str:
        return digest(self.to_wire())


@dataclass(frozen=True, slots=True)
class LearningBatchProcessed:
    work_item_id: str
    proposal_id: str


@dataclass(frozen=True, slots=True)
class LearningBatchResult:
    """Typed batch outcome; never a verdict or a Task state change."""

    processed: tuple[LearningBatchProcessed, ...] = ()
    failed: tuple[LearningBatchFailure, ...] = ()
    skipped: tuple[str, ...] = ()
    cursor: str | None = None
    cursor_sequence: int = 0


@dataclass(frozen=True, slots=True)
class LearningRetryRejection:
    work_item_id: str
    reason: LearningRetryRejectionReason


@dataclass(frozen=True, slots=True)
class LearningRetryResult:
    """Typed explicit-retry outcome; rejected IDs caused no write."""

    processed: tuple[LearningBatchProcessed, ...] = ()
    failed: tuple[LearningBatchFailure, ...] = ()
    rejected: tuple[LearningRetryRejection, ...] = ()


class LearningBatchStore:
    """Exclusive-write wrapper for the three batch namespaces in the sidecar root."""

    def __init__(self, root: Path, *, read_only: bool = False) -> None:
        self.root = root.absolute()
        self._records = KnowledgeRecordStore(self.root, read_only=read_only)

    def find_outcome(self, work_item_id: str) -> LearningBatchOutcome | None:
        return self._records.find(OUTCOMES_NAMESPACE, work_item_id, LearningBatchOutcome)

    def put_outcome(self, outcome: LearningBatchOutcome) -> LearningBatchOutcome:
        return self._records.put(OUTCOMES_NAMESPACE, outcome.work_item_id, outcome)

    def failures(self, work_item_id: str) -> tuple[LearningBatchFailure, ...]:
        """Return the contiguous attempt history of one work item (attempt 1..n)."""
        found: list[LearningBatchFailure] = []
        attempt = 1
        while attempt <= MAX_BATCH_SIZE * 10:
            record = self._records.find(
                BATCH_FAILURES_NAMESPACE, f"{work_item_id}:{attempt}", LearningBatchFailure
            )
            if record is None:
                break
            if record.work_item_id != work_item_id or record.attempt != attempt:
                raise KnowledgeError("STORE_CORRUPT")
            found.append(record)
            attempt += 1
        return tuple(found)

    def put_failure(self, failure: LearningBatchFailure) -> LearningBatchFailure:
        return self._records.put(BATCH_FAILURES_NAMESPACE, failure.failure_key, failure)

    def status(self, work_item_id: str) -> LearningWorkItemStatus:
        if self.find_outcome(work_item_id) is not None:
            return LearningWorkItemStatus.PROCESSED
        if (
            self._records.find(BATCH_FAILURES_NAMESPACE, f"{work_item_id}:1", LearningBatchFailure)
            is not None
        ):
            return LearningWorkItemStatus.FAILED
        return LearningWorkItemStatus.PENDING

    def latest_cursor(self) -> LearningBatchCursor | None:
        """Return the newest cursor of a contiguous, hash-chained sequence."""
        try:
            cursors = sorted(
                self._records.list(CURSORS_NAMESPACE, LearningBatchCursor),
                key=lambda item: item.sequence,
            )
        except (KnowledgeError, OSError) as error:
            raise LearningBatchError(LearningBatchErrorCode.CURSOR_CORRUPT) from error
        previous: LearningBatchCursor | None = None
        for expected, cursor in enumerate(cursors, start=1):
            chained = None if previous is None else previous.record_sha256()
            if cursor.sequence != expected or cursor.previous_cursor_sha256 != chained:
                raise LearningBatchError(LearningBatchErrorCode.CURSOR_CORRUPT)
            previous = cursor
        return previous

    def put_cursor(self, cursor: LearningBatchCursor) -> LearningBatchCursor:
        try:
            existing = self._records.find(CURSORS_NAMESPACE, cursor.cursor_key, LearningBatchCursor)
            if existing is not None and existing != cursor:
                raise LearningBatchError(LearningBatchErrorCode.CURSOR_CONFLICT)
            return self._records.put(CURSORS_NAMESPACE, cursor.cursor_key, cursor)
        except KnowledgeError as error:
            raise LearningBatchError(LearningBatchErrorCode.CURSOR_CONFLICT) from error


def _validate_batch_size(batch_size: object) -> int:
    if type(batch_size) is not int or not 1 <= batch_size <= MAX_BATCH_SIZE:
        raise LearningBatchError(LearningBatchErrorCode.BATCH_SIZE)
    return batch_size


def _validate_retry_ids(work_item_ids: object) -> tuple[str, ...]:
    if not isinstance(work_item_ids, (list, tuple)):
        raise LearningBatchError(LearningBatchErrorCode.RETRY_IDS)
    ids: list[str] = []
    for value in work_item_ids:
        if type(value) is not str or _EVENT_ID_PATTERN.fullmatch(value) is None:
            raise LearningBatchError(LearningBatchErrorCode.RETRY_IDS)
        ids.append(value)
    if not 1 <= len(ids) <= MAX_RETRY_ITEMS or len(set(ids)) != len(ids):
        raise LearningBatchError(LearningBatchErrorCode.RETRY_IDS)
    return tuple(ids)


def _safe_detail(error: BaseException) -> str:
    return redact_text(f"{type(error).__name__}: {error}").text[:DETAIL_LIMIT]


def _now() -> datetime:
    return datetime.now(UTC)


def learning_work_item_status(*, store_root: Path, work_item_id: str) -> LearningWorkItemStatus:
    """Read-only status: outcome => PROCESSED, else failure => FAILED, else PENDING."""
    if not store_root.is_dir():
        return LearningWorkItemStatus.PENDING
    return LearningBatchStore(store_root, read_only=True).status(work_item_id)


def _reason(error: Exception) -> LearningBatchFailureReason:
    if isinstance(error, LearningObservationSourceError):
        return LearningBatchFailureReason(error.code.value)
    if isinstance(error, LearningError):
        return LearningBatchFailureReason.PROPOSAL_CONFLICT
    if isinstance(error, (KnowledgeError, OSError)):
        return LearningBatchFailureReason.STORE_ERROR
    return LearningBatchFailureReason.UNEXPECTED_ERROR


def _process_item(
    project: ProjectWorkspace,
    *,
    repository_id: str,
    item: LearningCollectionWorkItem,
    store: LearningBatchStore,
    attempt: int,
    clock: Callable[[], datetime],
) -> LearningBatchOutcome | LearningBatchFailure:
    """Process one item in isolation; every exception becomes a failure record."""
    failure_error: Exception
    reason: LearningBatchFailureReason
    try:
        if item.event.repository_id != repository_id:
            raise LearningObservationSourceError(
                LearningObservationSourceCode.SCOPE_MISMATCH,
                "work item belongs to another Repository",
            )
        view = ProjectLearningStore(project).propose_observation_event(
            item.event, collected_at=clock()
        )
        outcome = LearningBatchOutcome(
            work_item_id=item.work_item_id,
            event_id=item.event.event_id,
            proposal_id=view.proposal.proposal_id,
            proposal_sha256=view.proposal.proposal_sha256,
        )
        return store.put_outcome(outcome)
    except Exception as error:  # Single-item failure is isolated and recorded.
        failure_error = error
        reason = _reason(error)
    failure = LearningBatchFailure(
        work_item_id=item.work_item_id,
        attempt=attempt,
        reason_code=reason,
        detail=_safe_detail(failure_error),
    )
    try:
        return store.put_failure(failure)
    except (KnowledgeError, OSError):
        # The item keeps its previous status and is safely replayed later.
        return failure


def process_learning_work_item_batch(
    project: ProjectWorkspace,
    *,
    repository_id: str,
    store_root: Path,
    batch_size: int = DEFAULT_BATCH_SIZE,
    clock: Callable[[], datetime] | None = None,
) -> LearningBatchResult:
    """Process at most ``batch_size`` PENDING work items after the persisted cursor.

    Order is work_item_id lexical order, starting after the cursor and wrapping to
    the beginning, so late items sorted before the cursor are not skipped. FAILED
    items are never retried here. A non-empty batch appends ``cursor-<n+1>``.
    """
    size = _validate_batch_size(batch_size)
    now = clock or _now
    if not store_root.is_dir():
        return LearningBatchResult()
    try:
        items = LearningWorkItemStore(store_root, read_only=True).list_items()
    except (KnowledgeError, OSError, ValueError) as error:
        raise LearningBatchError(LearningBatchErrorCode.WORK_ITEMS_UNREADABLE) from error
    reader = LearningBatchStore(store_root, read_only=True)
    cursor = reader.latest_cursor()
    ordered = sorted(items, key=lambda item: item.work_item_id)
    if cursor is not None:
        after = cursor.after_work_item_id
        ordered = [i for i in ordered if i.work_item_id > after] + [
            i for i in ordered if i.work_item_id <= after
        ]
    try:
        selected = [
            item
            for item in ordered
            if reader.status(item.work_item_id) is LearningWorkItemStatus.PENDING
        ][:size]
    except (KnowledgeError, OSError) as error:
        raise LearningBatchError(LearningBatchErrorCode.WORK_ITEMS_UNREADABLE) from error
    if not selected:
        return LearningBatchResult(
            cursor=None if cursor is None else cursor.after_work_item_id,
            cursor_sequence=0 if cursor is None else cursor.sequence,
        )
    store = LearningBatchStore(store_root)
    processed: list[LearningBatchProcessed] = []
    failed: list[LearningBatchFailure] = []
    skipped: list[str] = []
    for item in selected:
        try:
            if store.find_outcome(item.work_item_id) is not None:
                skipped.append(item.work_item_id)
                continue
        except (KnowledgeError, OSError):
            pass  # The isolated processing path records the store failure.
        result = _process_item(
            project,
            repository_id=repository_id,
            item=item,
            store=store,
            attempt=1,
            clock=now,
        )
        if isinstance(result, LearningBatchOutcome):
            processed.append(
                LearningBatchProcessed(
                    work_item_id=result.work_item_id, proposal_id=result.proposal_id
                )
            )
        else:
            failed.append(result)
    next_cursor = LearningBatchCursor(
        sequence=1 if cursor is None else cursor.sequence + 1,
        after_work_item_id=selected[-1].work_item_id,
        previous_cursor_sha256=None if cursor is None else cursor.record_sha256(),
    )
    written = store.put_cursor(next_cursor)
    return LearningBatchResult(
        processed=tuple(processed),
        failed=tuple(failed),
        skipped=tuple(skipped),
        cursor=written.after_work_item_id,
        cursor_sequence=written.sequence,
    )


def retry_failed_learning_work_items(
    project: ProjectWorkspace,
    *,
    repository_id: str,
    store_root: Path,
    work_item_ids: Sequence[str],
    clock: Callable[[], datetime] | None = None,
) -> LearningRetryResult:
    """Explicitly re-process only the given work items that are currently FAILED.

    IDs must be unique, 1-1000 and well-formed or nothing is read or written.
    Unknown or non-FAILED IDs are rejected without any write. A successful retry
    writes the outcome; another failure appends attempt ``max + 1`` and keeps every
    earlier failure record. The cursor is never read or written.
    """
    ids = _validate_retry_ids(work_item_ids)
    now = clock or _now
    if not store_root.is_dir():
        return LearningRetryResult(
            rejected=tuple(
                LearningRetryRejection(
                    work_item_id=work_item_id, reason=LearningRetryRejectionReason.UNKNOWN
                )
                for work_item_id in ids
            )
        )
    rejected: list[LearningRetryRejection] = []
    targets: list[tuple[LearningCollectionWorkItem, int]] = []
    try:
        items = LearningWorkItemStore(store_root, read_only=True)
        reader = LearningBatchStore(store_root, read_only=True)
        for work_item_id in ids:
            item = items.find_item(work_item_id)
            if item is None:
                rejected.append(
                    LearningRetryRejection(
                        work_item_id=work_item_id, reason=LearningRetryRejectionReason.UNKNOWN
                    )
                )
                continue
            if reader.status(work_item_id) is not LearningWorkItemStatus.FAILED:
                rejected.append(
                    LearningRetryRejection(
                        work_item_id=work_item_id,
                        reason=LearningRetryRejectionReason.NOT_FAILED,
                    )
                )
                continue
            targets.append((item, len(reader.failures(work_item_id)) + 1))
    except (KnowledgeError, OSError, ValueError) as error:
        raise LearningBatchError(LearningBatchErrorCode.WORK_ITEMS_UNREADABLE) from error
    if not targets:
        return LearningRetryResult(rejected=tuple(rejected))
    store = LearningBatchStore(store_root)
    processed: list[LearningBatchProcessed] = []
    failed: list[LearningBatchFailure] = []
    for item, attempt in targets:
        result = _process_item(
            project,
            repository_id=repository_id,
            item=item,
            store=store,
            attempt=attempt,
            clock=now,
        )
        if isinstance(result, LearningBatchOutcome):
            processed.append(
                LearningBatchProcessed(
                    work_item_id=result.work_item_id, proposal_id=result.proposal_id
                )
            )
        else:
            failed.append(result)
    return LearningRetryResult(
        processed=tuple(processed), failed=tuple(failed), rejected=tuple(rejected)
    )


__all__ = [
    "BATCH_FAILURES_NAMESPACE",
    "CURSORS_NAMESPACE",
    "DEFAULT_BATCH_SIZE",
    "MAX_BATCH_SIZE",
    "MAX_RETRY_ITEMS",
    "OUTCOMES_NAMESPACE",
    "LearningBatchCursor",
    "LearningBatchError",
    "LearningBatchErrorCode",
    "LearningBatchFailure",
    "LearningBatchFailureReason",
    "LearningBatchOutcome",
    "LearningBatchProcessed",
    "LearningBatchResult",
    "LearningBatchStore",
    "LearningRetryRejection",
    "LearningRetryRejectionReason",
    "LearningRetryResult",
    "LearningWorkItemStatus",
    "learning_work_item_status",
    "process_learning_work_item_batch",
    "retry_failed_learning_work_items",
]
