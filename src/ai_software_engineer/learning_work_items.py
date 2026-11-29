"""Durable, idempotent Learning collection work items registered after acceptance.

A ``LearningCollectionWorkItem`` records that one project observation of an
accepted Coder/QA/Reviewer report is pending collection. Its identity is exactly
the ``LearningCollectionEvent.event_id`` of that observation. Items are stored in
the sidecar content-verified ``KnowledgeRecordStore`` (namespace ``work-items``,
keyed by event ID). Records contain no timestamps, so replay is byte-identical;
a conflicting record under the same key is reported and never overwritten.

Registration never raises into the acceptance path. Every failure becomes a
redacted, bounded ``LearningRegistrationFailure`` record (namespace
``registration-failures``), and ``reconcile_learning_work_items`` can later
backfill missing items from the current accepted publication view. Neither
path executes collection, calls a model provider, or changes Task state or
verdicts.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Final, Literal, Protocol, Self

from pydantic import StringConstraints, model_validator

from ai_software_engineer.domain.artifact import (
    Artifact,
    ImplementationReportArtifact,
    QaReportArtifact,
    ReviewReportArtifact,
)
from ai_software_engineer.domain.model import DomainModel
from ai_software_engineer.knowledge.models import KnowledgeError, digest
from ai_software_engineer.knowledge.store import KnowledgeRecordStore
from ai_software_engineer.learning_events import (
    LearningCollectionEvent,
    LearningEventId,
    LearningEventScopeMismatch,
    TaskOwnership,
    verify_task_scope,
)
from ai_software_engineer.redaction import redact_text

if TYPE_CHECKING:
    from ai_software_engineer.work_queue.execution_store import AcceptedRoleArtifact

WORK_ITEMS_NAMESPACE: Final = "work-items"
FAILURES_NAMESPACE: Final = "registration-failures"
LEARNING_COLLECTION_DIRECTORY: Final = "learning-collection"
_DETAIL_LIMIT: Final = 512
_FIELD_LIMIT: Final = 256

_BoundedField = Annotated[str, StringConstraints(min_length=1, max_length=_FIELD_LIMIT)]
_BoundedDetail = Annotated[str, StringConstraints(max_length=_DETAIL_LIMIT)]
_OBSERVING_REPORTS: Final = (
    ImplementationReportArtifact,
    QaReportArtifact,
    ReviewReportArtifact,
)


class LearningRegistrationReason(StrEnum):
    """Stable, non-secret reason codes for a registration that did not complete."""

    STORE_ERROR = "STORE_ERROR"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    SCOPE_MISMATCH = "SCOPE_MISMATCH"
    CONFLICT = "CONFLICT"
    DIGEST_MISMATCH = "DIGEST_MISMATCH"
    BINDING_MISMATCH = "BINDING_MISMATCH"
    ARTIFACT_UNREADABLE = "ARTIFACT_UNREADABLE"


class WorkItemPutOutcome(StrEnum):
    REGISTERED = "REGISTERED"
    EXISTING = "EXISTING"
    CONFLICT = "CONFLICT"


class LearningCollectionWorkItem(DomainModel):
    """Immutable pending-collection record whose identity is the event ID."""

    schema_version: Literal["v0.1"] = "v0.1"
    kind: Literal["learning_collection_work_item"] = "learning_collection_work_item"
    work_item_id: LearningEventId
    status: Literal["REGISTERED"] = "REGISTERED"
    event: LearningCollectionEvent

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        if self.work_item_id != self.event.event_id:
            raise ValueError("Learning work item ID must equal its event_id")
        return self

    @classmethod
    def from_event(cls, event: LearningCollectionEvent) -> LearningCollectionWorkItem:
        return cls(work_item_id=event.event_id, event=event)


class LearningRegistrationFailure(DomainModel):
    """Auditable, redacted and bounded record of one failed registration."""

    schema_version: Literal["v0.1"] = "v0.1"
    kind: Literal["learning_registration_failure"] = "learning_registration_failure"
    task_id: _BoundedField
    artifact_id: _BoundedField
    artifact_sha256: _BoundedField
    run_id: _BoundedField
    observation_id: _BoundedField | None = None
    reason_code: LearningRegistrationReason
    detail: _BoundedDetail = ""

    @property
    def failure_key(self) -> str:
        return digest(self.to_wire())


@dataclass(frozen=True, slots=True)
class LearningRegistrationResult:
    """Typed registration outcome; never a verdict or a Task state change."""

    registered: tuple[str, ...] = ()
    existing: tuple[str, ...] = ()
    failures: tuple[LearningRegistrationFailure, ...] = ()


@dataclass(frozen=True, slots=True)
class LearningReconcileSkip:
    artifact_id: str
    reason: Literal["RETIRED"] | LearningRegistrationReason
    observation_id: str | None = None


@dataclass(frozen=True, slots=True)
class LearningReconcileResult:
    registered: tuple[str, ...] = ()
    existing: tuple[str, ...] = ()
    skipped: tuple[LearningReconcileSkip, ...] = field(default=())


class _Receipt(Protocol):
    @property
    def artifact_id(self) -> str: ...

    @property
    def sha256(self) -> str: ...


class LearningAcceptanceQueue(Protocol):
    """The accepted-publication view used by ``AcceptedArtifactStore``."""

    def admission(self, task_id: str) -> object | None: ...

    def accepted(self, task_id: str) -> tuple[AcceptedRoleArtifact, ...]: ...

    def rejected_output_artifact_ids(self, task_id: str) -> frozenset[str]: ...


class LearningArtifactReader(Protocol):
    def get(self, artifact_id: str) -> Artifact: ...


def _bounded(value: object) -> str:
    text = str(value)[:_FIELD_LIMIT]
    return text if text.strip() else "unknown"


def _safe_detail(error: BaseException | str) -> str:
    raw = error if isinstance(error, str) else f"{type(error).__name__}: {error}"
    return redact_text(raw).text[:_DETAIL_LIMIT]


class LearningWorkItemStore:
    """Content-verified sidecar store for work items and registration failures."""

    def __init__(self, root: Path, *, read_only: bool = False) -> None:
        self.root = root.absolute()
        self._records = KnowledgeRecordStore(self.root, read_only=read_only)

    def find_item(self, work_item_id: str) -> LearningCollectionWorkItem | None:
        return self._records.find(WORK_ITEMS_NAMESPACE, work_item_id, LearningCollectionWorkItem)

    def put_item(self, item: LearningCollectionWorkItem) -> WorkItemPutOutcome:
        """Publish exclusively; identical replay is EXISTING, other content CONFLICT."""
        existing = self.find_item(item.work_item_id)
        if existing is not None:
            return WorkItemPutOutcome.EXISTING if existing == item else WorkItemPutOutcome.CONFLICT
        try:
            self._records.put(WORK_ITEMS_NAMESPACE, item.work_item_id, item)
        except KnowledgeError as error:
            if str(error) == "RECORD_CONFLICT":
                return WorkItemPutOutcome.CONFLICT
            raise
        return WorkItemPutOutcome.REGISTERED

    def list_items(self) -> tuple[LearningCollectionWorkItem, ...]:
        return self._records.list(WORK_ITEMS_NAMESPACE, LearningCollectionWorkItem)

    def put_failure(self, failure: LearningRegistrationFailure) -> LearningRegistrationFailure:
        return self._records.put(FAILURES_NAMESPACE, failure.failure_key, failure)

    def list_failures(self) -> tuple[LearningRegistrationFailure, ...]:
        return self._records.list(FAILURES_NAMESPACE, LearningRegistrationFailure)


def optional_learning_registrar(
    store_root: Path,
    *,
    team_id: str,
    project_id: str,
    repository_id: str,
    task_id: str,
    enabled: bool = True,
) -> LearningWorkItemRegistrar | None:
    """Return a registrar, or None when the owning identities are not valid Learning scope.

    Wiring Learning registration into a collector or store must never make that
    collector fail to construct; without a valid scope there is nothing to register.
    ``enabled=False`` (automatic collection switched off) returns None without IO,
    so acceptance neither registers nor triggers; explicit entry points are unaffected.
    """
    if not enabled:
        return None
    try:
        ownership = TaskOwnership(
            team_id=team_id, project_id=project_id, repository_id=repository_id, task_id=task_id
        )
    except ValueError:
        return None
    return LearningWorkItemRegistrar(store_root, ownership)


class LearningWorkItemRegistrar:
    """Register one work item per observation of an accepted report; never raises."""

    def __init__(
        self,
        store_root: Path,
        ownership: TaskOwnership,
        *,
        store: LearningWorkItemStore | None = None,
    ) -> None:
        self.store_root = store_root
        self.ownership = ownership
        self._store = store

    def _open_store(self) -> LearningWorkItemStore:
        if self._store is None:
            self._store = LearningWorkItemStore(self.store_root)
        return self._store

    def register_accepted(
        self, artifact: Artifact, receipt: _Receipt, run_id: str
    ) -> LearningRegistrationResult:
        try:
            return self._register(artifact, receipt, run_id)
        except Exception as error:  # Registration must never affect acceptance.
            try:
                failure = LearningRegistrationFailure(
                    task_id=_bounded(getattr(artifact, "task_id", "unknown")),
                    artifact_id=_bounded(getattr(artifact, "artifact_id", "unknown")),
                    artifact_sha256=_bounded(getattr(receipt, "sha256", "unknown")),
                    run_id=_bounded(run_id),
                    reason_code=LearningRegistrationReason.STORE_ERROR,
                    detail=_safe_detail(error),
                )
            except Exception:
                return LearningRegistrationResult()
            self._record_failure(failure)
            return LearningRegistrationResult(failures=(failure,))

    def _record_failure(self, failure: LearningRegistrationFailure) -> None:
        try:
            self._open_store().put_failure(failure)
        except Exception:  # A failing failure record is itself suppressed.
            return

    def _register(
        self, artifact: Artifact, receipt: _Receipt, run_id: str
    ) -> LearningRegistrationResult:
        if not isinstance(artifact, _OBSERVING_REPORTS):
            return LearningRegistrationResult()
        observations = artifact.content.project_observations
        if not observations:
            return LearningRegistrationResult()

        def failure(
            reason: LearningRegistrationReason,
            detail: BaseException | str,
            observation_id: str | None = None,
        ) -> LearningRegistrationFailure:
            return LearningRegistrationFailure(
                task_id=_bounded(artifact.task_id),
                artifact_id=_bounded(artifact.artifact_id),
                artifact_sha256=_bounded(receipt.sha256),
                run_id=_bounded(run_id),
                observation_id=observation_id,
                reason_code=reason,
                detail=_safe_detail(detail),
            )

        early: LearningRegistrationFailure | None = None
        if (
            receipt.artifact_id != artifact.artifact_id
            or receipt.sha256 != artifact.integrity.sha256
        ):
            early = failure(
                LearningRegistrationReason.DIGEST_MISMATCH,
                "accepted receipt does not match the sealed Artifact digest",
            )
        elif run_id != artifact.producer.run_id:
            early = failure(
                LearningRegistrationReason.BINDING_MISMATCH,
                "accepted run_id does not match the Artifact producer",
            )
        if early is not None:
            self._record_failure(early)
            return LearningRegistrationResult(failures=(early,))

        registered: list[str] = []
        existing: list[str] = []
        failures: list[LearningRegistrationFailure] = []
        for observation in observations:
            obs_id = observation.observation_id
            try:
                event = LearningCollectionEvent.create(
                    team_id=self.ownership.team_id,
                    project_id=self.ownership.project_id,
                    repository_id=self.ownership.repository_id,
                    task_id=artifact.task_id,
                    run_id=run_id,
                    role=artifact.producer.role.value,
                    artifact_id=artifact.artifact_id,
                    artifact_sha256=receipt.sha256,
                    source_revision=artifact.source_revision,
                    observation_id=obs_id,
                )
                verify_task_scope(event, self.ownership)
                item = LearningCollectionWorkItem.from_event(event)
            except LearningEventScopeMismatch as error:
                failures.append(failure(LearningRegistrationReason.SCOPE_MISMATCH, error, obs_id))
                continue
            except ValueError as error:
                failures.append(failure(LearningRegistrationReason.VALIDATION_ERROR, error, obs_id))
                continue
            try:
                outcome = self._open_store().put_item(item)
            except Exception as error:
                failures.append(failure(LearningRegistrationReason.STORE_ERROR, error, obs_id))
                continue
            if outcome is WorkItemPutOutcome.REGISTERED:
                registered.append(item.work_item_id)
            elif outcome is WorkItemPutOutcome.EXISTING:
                existing.append(item.work_item_id)
            else:
                failures.append(
                    failure(
                        LearningRegistrationReason.CONFLICT,
                        "a different record already uses this event_id",
                        obs_id,
                    )
                )
        for item_failure in failures:
            self._record_failure(item_failure)
        return LearningRegistrationResult(
            registered=tuple(registered), existing=tuple(existing), failures=tuple(failures)
        )


def _rejected_ids(queue: LearningAcceptanceQueue, task_id: str) -> frozenset[str]:
    rejected = frozenset(queue.rejected_output_artifact_ids(task_id))
    static: Callable[[str], Iterable[str]] | None = getattr(
        queue, "rejected_static_qa_artifact_ids", None
    )
    if static is not None:
        rejected = rejected | frozenset(static(task_id))
    return rejected


@dataclass(frozen=True, slots=True)
class _ValidatedReport:
    publication: AcceptedRoleArtifact
    artifact: Artifact


def _validated_accepted_reports(
    registrar: LearningWorkItemRegistrar,
    *,
    ownership: TaskOwnership,
    queue: LearningAcceptanceQueue,
    artifacts: LearningArtifactReader,
) -> Iterator[_ValidatedReport | LearningReconcileSkip]:
    """Yield accepted, digest/binding-verified reports or fail-closed skips, in order.

    Shared by reconcile and backfill. Only SQL publication records are considered;
    publications retired by a consumed rejection decision are RETIRED; foreign Task,
    unreadable Artifact, digest or Task/run/source mismatch fail closed and record a
    ``registration-failures`` entry exactly as before.
    """
    task_id = ownership.task_id
    if queue.admission(task_id) is None:
        return
    rejected = _rejected_ids(queue, task_id)
    seen: set[str] = set()

    def fail(
        publication: AcceptedRoleArtifact,
        reason: LearningRegistrationReason,
        detail: BaseException | str,
    ) -> LearningReconcileSkip:
        receipt = publication.receipt
        record = LearningRegistrationFailure(
            task_id=_bounded(publication.task_id),
            artifact_id=_bounded(receipt.artifact_id),
            artifact_sha256=_bounded(receipt.sha256),
            run_id=_bounded(publication.run_id),
            reason_code=reason,
            detail=_safe_detail(detail),
        )
        registrar._record_failure(record)
        return LearningReconcileSkip(artifact_id=receipt.artifact_id, reason=reason)

    for publication in queue.accepted(task_id):
        receipt = publication.receipt
        identity = receipt.artifact_id
        if identity in seen:
            continue
        seen.add(identity)
        if identity in rejected:
            yield LearningReconcileSkip(artifact_id=identity, reason="RETIRED")
            continue
        if publication.task_id != task_id:
            yield fail(publication, LearningRegistrationReason.BINDING_MISMATCH, "foreign Task")
            continue
        try:
            artifact = artifacts.get(identity)
        except Exception as error:
            yield fail(publication, LearningRegistrationReason.ARTIFACT_UNREADABLE, error)
            continue
        if artifact.artifact_id != identity or artifact.integrity.sha256 != receipt.sha256:
            yield fail(
                publication,
                LearningRegistrationReason.DIGEST_MISMATCH,
                "accepted publication digest does not match the sealed Artifact",
            )
            continue
        if (
            artifact.task_id != task_id
            or artifact.producer.run_id != publication.run_id
            or artifact.source_revision != publication.source_revision
        ):
            yield fail(
                publication,
                LearningRegistrationReason.BINDING_MISMATCH,
                "Artifact Task, run or source revision differs from its publication",
            )
            continue
        yield _ValidatedReport(publication=publication, artifact=artifact)


def reconcile_learning_work_items(
    store: LearningWorkItemStore,
    *,
    ownership: TaskOwnership,
    queue: LearningAcceptanceQueue,
    artifacts: LearningArtifactReader,
) -> LearningReconcileResult:
    """Backfill missing work items from the current accepted publication view.

    Only SQL publication records are considered (legacy receipts carry no run
    binding); publications retired by a consumed rejection decision are excluded,
    exactly as ``AcceptedArtifactStore`` does. Each sealed Artifact must match its
    publication digest, Task, run and source revision; otherwise it is skipped
    fail-closed with a recorded reason. No provider is called; replay is idempotent.
    """
    registrar = LearningWorkItemRegistrar(store.root, ownership, store=store)
    registered: list[str] = []
    existing: list[str] = []
    skipped: list[LearningReconcileSkip] = []
    for entry in _validated_accepted_reports(
        registrar, ownership=ownership, queue=queue, artifacts=artifacts
    ):
        if isinstance(entry, LearningReconcileSkip):
            skipped.append(entry)
            continue
        publication, artifact = entry.publication, entry.artifact
        outcome = registrar.register_accepted(artifact, publication.receipt, publication.run_id)
        registered.extend(outcome.registered)
        existing.extend(outcome.existing)
        skipped.extend(
            LearningReconcileSkip(
                artifact_id=artifact.artifact_id,
                reason=item.reason_code,
                observation_id=item.observation_id,
            )
            for item in outcome.failures
        )
    return LearningReconcileResult(
        registered=tuple(registered), existing=tuple(existing), skipped=tuple(skipped)
    )
