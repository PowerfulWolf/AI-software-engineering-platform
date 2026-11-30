"""Explicit, bounded and auditable Learning work item backfill for historical reports.

``backfill_learning_work_items`` scans the accepted publications of caller-supplied
Tasks of one Project/Repository and registers L5 work items for accepted reports
that carry ``project_observations`` but were never registered. It reuses the
shared reconcile validation (``_validated_accepted_reports``: SQL publication only,
RETIRED, digest/binding fail-closed) and ``LearningWorkItemRegistrar``.

* Reports without observations are skipped with ``NO_OBSERVATIONS``; no model is
  called and no discovery is synthesized.
* Reports whose every observation already has a work item do not consume the
  limit; they only increment ``already_registered_count`` so reruns progress.
* At most ``limit`` reports are registered per call; ``remaining`` signals more and
  ``remaining_count`` states how many still-pending reports this call left
  unprocessed (``remaining == (remaining_count > 0)``). The count comes from a
  read-only scan after the limit stop: it never registers work items, never writes
  ``registration-failures`` and never changes ``backfilled``/``skipped``/
  ``already_registered_count``.
* Each call writes one timestamp-free ``LearningBackfillAudit`` into the existing
  sidecar ``KnowledgeRecordStore`` namespace ``backfill-audits`` keyed by the
  digest of its wire form (find before put; identical runs deduplicate). Audit
  write failures are suppressed and never change the returned result. Legacy
  audits without ``remaining_count`` read back as ``None`` (unknown) and keep their
  exact wire form and ``audit_key``; they are never rewritten.

The function never reads the automatic collection switch, never creates a
proposal, and never rewrites reports, work items, cursors, proposals or decisions.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Final, Literal, Self

from pydantic import Field, StrictBool, StrictInt, StringConstraints, model_validator

from ai_software_engineer.domain.artifact import (
    ImplementationReportArtifact,
    QaReportArtifact,
    ReviewReportArtifact,
)
from ai_software_engineer.domain.model import DomainModel
from ai_software_engineer.knowledge.models import digest
from ai_software_engineer.knowledge.store import KnowledgeRecordStore
from ai_software_engineer.learning_events import LearningCollectionEvent, TaskOwnership
from ai_software_engineer.learning_work_items import (
    LearningAcceptanceQueue,
    LearningArtifactReader,
    LearningReconcileSkip,
    LearningRegistrationFailure,
    LearningWorkItemRegistrar,
    LearningWorkItemStore,
    _validated_accepted_reports,
)

DEFAULT_BACKFILL_LIMIT: Final = 20
MAX_BACKFILL_LIMIT: Final = 200
BACKFILL_AUDITS_NAMESPACE: Final = "backfill-audits"
MAX_AUDIT_SKIPS: Final = 1000
_FIELD_LIMIT: Final = 256

_Field = Annotated[str, StringConstraints(min_length=1, max_length=_FIELD_LIMIT)]
_OBSERVING_REPORTS: Final = (
    ImplementationReportArtifact,
    QaReportArtifact,
    ReviewReportArtifact,
)


class LearningBackfillSkipReason(StrEnum):
    """Stable, non-secret reasons a historical report was not backfilled."""

    NO_OBSERVATIONS = "NO_OBSERVATIONS"
    RETIRED = "RETIRED"
    SCOPE_MISMATCH = "SCOPE_MISMATCH"
    STORE_ERROR = "STORE_ERROR"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    CONFLICT = "CONFLICT"
    DIGEST_MISMATCH = "DIGEST_MISMATCH"
    BINDING_MISMATCH = "BINDING_MISMATCH"
    ARTIFACT_UNREADABLE = "ARTIFACT_UNREADABLE"


class LearningBackfillEntry(DomainModel):
    """One historical report handed to the registrar in this call."""

    task_id: _Field
    artifact_id: _Field
    registered_work_item_ids: tuple[_Field, ...] = ()
    existing_work_item_ids: tuple[_Field, ...] = ()


class LearningBackfillSkip(DomainModel):
    """One report (or Task scope) skipped with an auditable reason."""

    task_id: _Field
    artifact_id: _Field | None = None
    reason: LearningBackfillSkipReason
    observation_id: _Field | None = None


class LearningBackfillAudit(DomainModel):
    """Timestamp-free audit of one backfill call; keyed by its own digest."""

    schema_version: Literal["v0.1"] = "v0.1"
    kind: Literal["learning_backfill_audit"] = "learning_backfill_audit"
    repository_id: _Field
    limit: Annotated[StrictInt, Field(ge=1, le=MAX_BACKFILL_LIMIT)]
    backfilled: tuple[LearningBackfillEntry, ...] = ()
    skipped: tuple[LearningBackfillSkip, ...] = Field(default=(), max_length=MAX_AUDIT_SKIPS)
    skipped_overflow_count: Annotated[StrictInt, Field(ge=0)] = 0
    already_registered_count: Annotated[StrictInt, Field(ge=0)] = 0
    remaining: StrictBool = False
    # Optional and absent in legacy audits, so their wire bytes and audit_key are
    # unchanged; ``None`` means the count is unknown, never zero.
    remaining_count: Annotated[StrictInt, Field(ge=0)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_remaining_count(self) -> Self:
        if self.remaining_count is not None and self.remaining != (self.remaining_count > 0):
            raise ValueError("remaining must equal remaining_count > 0")
        return self

    @property
    def audit_key(self) -> str:
        return digest(self.to_wire())


@dataclass(frozen=True, slots=True)
class LearningBackfillResult:
    """Typed backfill outcome; never a verdict, proposal or Task state change."""

    backfilled: tuple[LearningBackfillEntry, ...]
    skipped: tuple[LearningBackfillSkip, ...]
    already_registered_count: int
    remaining: bool
    limit: int
    remaining_count: int

    def __post_init__(self) -> None:
        if type(self.remaining_count) is not int or self.remaining_count < 0:
            raise ValueError("remaining_count must be a non-negative integer")
        if self.remaining != (self.remaining_count > 0):
            raise ValueError("remaining must equal remaining_count > 0")


class _SilentRegistrar(LearningWorkItemRegistrar):
    """Counting-only registrar: validation failures are never persisted."""

    def _record_failure(self, failure: LearningRegistrationFailure) -> None:
        return


def _bounded(value: object) -> str:
    text = str(value)[:_FIELD_LIMIT]
    return text if text.strip() else "unknown"


def _validate_limit(limit: object) -> int:
    if type(limit) is not int or not 1 <= limit <= MAX_BACKFILL_LIMIT:
        raise ValueError(f"backfill limit must be an integer in 1..{MAX_BACKFILL_LIMIT}")
    return limit


def _fully_registered(
    store: LearningWorkItemStore,
    ownership: TaskOwnership,
    entry_artifact: ImplementationReportArtifact | QaReportArtifact | ReviewReportArtifact,
    run_id: str,
    artifact_sha256: str,
) -> bool:
    observations = entry_artifact.content.project_observations
    try:
        for observation in observations:
            event = LearningCollectionEvent.create(
                team_id=ownership.team_id,
                project_id=ownership.project_id,
                repository_id=ownership.repository_id,
                task_id=entry_artifact.task_id,
                run_id=run_id,
                role=entry_artifact.producer.role.value,
                artifact_id=entry_artifact.artifact_id,
                artifact_sha256=artifact_sha256,
                source_revision=entry_artifact.source_revision,
                observation_id=observation.observation_id,
            )
            if store.find_item(event.event_id) is None:
                return False
    except Exception:  # Let the registrar classify and record the failure.
        return False
    return True


def _skip(
    task_id: str,
    reason: str,
    artifact_id: str | None = None,
    observation_id: str | None = None,
) -> LearningBackfillSkip:
    return LearningBackfillSkip(
        task_id=_bounded(task_id),
        artifact_id=None if artifact_id is None else _bounded(artifact_id),
        reason=LearningBackfillSkipReason(str(reason)),
        observation_id=None if observation_id is None else _bounded(observation_id),
    )


def _count_pending(
    store: LearningWorkItemStore,
    *,
    team_id: str,
    project_id: str,
    repository_id: str,
    tasks: Sequence[str],
    start_artifact_id: str,
    queue: LearningAcceptanceQueue,
    artifacts: LearningArtifactReader,
) -> int:
    """Read-only count of pending reports from the stop report (inclusive) onward.

    ``tasks[0]`` is the Task where the limit stopped; its reports before
    ``start_artifact_id`` were already handled by the main loop. Later Tasks are
    counted completely. No work item, failure record or audit is written.
    """
    count = 0
    for index, task_id in enumerate(tasks):
        try:
            ownership = TaskOwnership(
                team_id=team_id,
                project_id=project_id,
                repository_id=repository_id,
                task_id=task_id,
            )
        except ValueError:
            continue
        registrar = _SilentRegistrar(store.root, ownership, store=store)
        started = index > 0
        for entry in _validated_accepted_reports(
            registrar, ownership=ownership, queue=queue, artifacts=artifacts
        ):
            if isinstance(entry, LearningReconcileSkip):
                if not started and entry.artifact_id == start_artifact_id:
                    started = True
                continue
            publication, artifact = entry.publication, entry.artifact
            if not started:
                if artifact.artifact_id != start_artifact_id:
                    continue
                started = True
            if (
                not isinstance(artifact, _OBSERVING_REPORTS)
                or not artifact.content.project_observations
            ):
                continue
            if _fully_registered(
                store, ownership, artifact, publication.run_id, publication.receipt.sha256
            ):
                continue
            count += 1
    return count


def backfill_learning_work_items(
    store: LearningWorkItemStore,
    *,
    team_id: str,
    project_id: str,
    repository_id: str,
    task_ids: Iterable[str],
    queue: LearningAcceptanceQueue,
    artifacts: LearningArtifactReader,
    limit: int = DEFAULT_BACKFILL_LIMIT,
) -> LearningBackfillResult:
    """Register work items for at most ``limit`` unregistered accepted reports.

    Raises ``ValueError`` before any read or write when ``limit`` is not a strict
    integer in ``1..MAX_BACKFILL_LIMIT``.
    """
    bounded_limit = _validate_limit(limit)
    ordered = sorted({str(task_id) for task_id in task_ids})
    backfilled: list[LearningBackfillEntry] = []
    skipped: list[LearningBackfillSkip] = []
    already_registered = 0
    remaining = False
    stop_index = 0
    stop_artifact_id = ""

    for task_index, task_id in enumerate(ordered):
        if remaining:
            break
        try:
            ownership = TaskOwnership(
                team_id=team_id,
                project_id=project_id,
                repository_id=repository_id,
                task_id=task_id,
            )
        except ValueError:
            skipped.append(_skip(task_id, LearningBackfillSkipReason.SCOPE_MISMATCH))
            continue
        registrar = LearningWorkItemRegistrar(store.root, ownership, store=store)
        for entry in _validated_accepted_reports(
            registrar, ownership=ownership, queue=queue, artifacts=artifacts
        ):
            if isinstance(entry, LearningReconcileSkip):
                skipped.append(
                    _skip(task_id, entry.reason, entry.artifact_id, entry.observation_id)
                )
                continue
            publication, artifact = entry.publication, entry.artifact
            if (
                not isinstance(artifact, _OBSERVING_REPORTS)
                or not artifact.content.project_observations
            ):
                skipped.append(
                    _skip(task_id, LearningBackfillSkipReason.NO_OBSERVATIONS, artifact.artifact_id)
                )
                continue
            if _fully_registered(
                store, ownership, artifact, publication.run_id, publication.receipt.sha256
            ):
                already_registered += 1
                continue
            if len(backfilled) >= bounded_limit:
                remaining = True
                stop_index = task_index
                stop_artifact_id = artifact.artifact_id
                break
            outcome = registrar.register_accepted(artifact, publication.receipt, publication.run_id)
            backfilled.append(
                LearningBackfillEntry(
                    task_id=_bounded(task_id),
                    artifact_id=_bounded(artifact.artifact_id),
                    registered_work_item_ids=outcome.registered,
                    existing_work_item_ids=outcome.existing,
                )
            )
            skipped.extend(
                _skip(task_id, failure.reason_code, artifact.artifact_id, failure.observation_id)
                for failure in outcome.failures
            )

    remaining_count = 0
    if remaining:
        counted = _count_pending(
            store,
            team_id=team_id,
            project_id=project_id,
            repository_id=repository_id,
            tasks=ordered[stop_index:],
            start_artifact_id=stop_artifact_id,
            queue=queue,
            artifacts=artifacts,
        )
        # The stop report itself was observed pending, so at least one remains.
        remaining_count = max(1, counted)

    result = LearningBackfillResult(
        backfilled=tuple(backfilled),
        skipped=tuple(skipped),
        already_registered_count=already_registered,
        remaining=remaining,
        limit=bounded_limit,
        remaining_count=remaining_count,
    )
    _record_audit(store, repository_id, result)
    return result


def _record_audit(
    store: LearningWorkItemStore, repository_id: str, result: LearningBackfillResult
) -> None:
    with suppress(Exception):  # Audit failures never change the backfill result.
        audit = LearningBackfillAudit(
            repository_id=_bounded(repository_id),
            limit=result.limit,
            backfilled=result.backfilled,
            skipped=result.skipped[:MAX_AUDIT_SKIPS],
            skipped_overflow_count=max(0, len(result.skipped) - MAX_AUDIT_SKIPS),
            already_registered_count=result.already_registered_count,
            remaining=result.remaining,
            remaining_count=result.remaining_count,
        )
        records = KnowledgeRecordStore(store.root)
        key = audit.audit_key
        if records.find(BACKFILL_AUDITS_NAMESPACE, key, LearningBackfillAudit) is None:
            records.put(BACKFILL_AUDITS_NAMESPACE, key, audit)


def list_learning_backfill_audits(
    store: LearningWorkItemStore,
) -> tuple[LearningBackfillAudit, ...]:
    """Read-only view of recorded backfill audits."""
    if not store.root.is_dir():
        return ()
    return KnowledgeRecordStore(store.root, read_only=True).list(
        BACKFILL_AUDITS_NAMESPACE, LearningBackfillAudit
    )


__all__ = [
    "BACKFILL_AUDITS_NAMESPACE",
    "DEFAULT_BACKFILL_LIMIT",
    "MAX_AUDIT_SKIPS",
    "MAX_BACKFILL_LIMIT",
    "LearningBackfillAudit",
    "LearningBackfillEntry",
    "LearningBackfillResult",
    "LearningBackfillSkip",
    "LearningBackfillSkipReason",
    "backfill_learning_work_items",
    "list_learning_backfill_audits",
]
