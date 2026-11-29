"""Automatic Learning collection entry (L7).

``AutomaticLearningCollector.trigger`` runs at most one bounded L6 batch
(``process_learning_work_item_batch``) for one Repository sidecar
``learning-collection`` store. It is invoked after an owner-fenced report acceptance
and its L5 work item registration, and it never raises into that path.

* A cross-process non-blocking ``flock`` on ``<store_root>.parent /
  learning-collection-auto.lock`` serializes automatic triggers. When the lock is
  held the trigger returns ``BUSY`` and writes nothing; pending items remain for the
  next trigger or for explicit ``ProjectLearningStore.collect``.
* Single-item failures keep the existing L6 ``batch-failures`` records. FAILED items
  are never retried here; explicit retry remains the only retry path.
* A whole-call failure becomes one redacted, bounded, timestamp-free
  ``LearningAutoCollectionFailure`` stored under ``auto-collection-failures`` keyed
  by the digest of its wire form, so identical failures are deduplicated. A failure
  to write that record is suppressed as well.

The module never calls a model provider, never writes an authorization, decision or
knowledge selection, and never touches Task, WorkItem, Lease or verdict state.
"""

from __future__ import annotations

import fcntl
import os
import stat
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Final, Literal, Protocol, Self

from pydantic import StringConstraints, TypeAdapter, model_validator

from ai_software_engineer.domain.identity import RepositoryId
from ai_software_engineer.domain.model import DomainModel
from ai_software_engineer.knowledge.models import KnowledgeError, digest
from ai_software_engineer.knowledge.store import KnowledgeRecordStore
from ai_software_engineer.learning_batch import (
    DEFAULT_BATCH_SIZE,
    LearningBatchError,
    LearningBatchErrorCode,
    LearningBatchResult,
    process_learning_work_item_batch,
)
from ai_software_engineer.learning_work_items import optional_learning_registrar
from ai_software_engineer.project_workspace import ProjectWorkspace, ProjectWorkspaceRegistry
from ai_software_engineer.redaction import redact_text
from ai_software_engineer.team_workspace import TeamWorkspace

AUTO_COLLECTION_FAILURES_NAMESPACE: Final = "auto-collection-failures"
AUTO_COLLECTION_LOCK_NAME: Final = "learning-collection-auto.lock"
DETAIL_LIMIT: Final = 512
MAX_LISTED_FAILURES: Final = 512

_Detail = Annotated[str, StringConstraints(max_length=DETAIL_LIMIT)]


class LearningAutoCollectionReason(StrEnum):
    """Stable, non-secret reason codes for one failed automatic trigger."""

    BATCH_ERROR = "BATCH_ERROR"
    PROJECT_UNAVAILABLE = "PROJECT_UNAVAILABLE"
    STORE_ERROR = "STORE_ERROR"
    UNEXPECTED_ERROR = "UNEXPECTED_ERROR"


class LearningAutoCollectionStatus(StrEnum):
    PROCESSED = "PROCESSED"
    BUSY = "BUSY"
    FAILED = "FAILED"


class LearningAutoCollectionFailure(DomainModel):
    """Immutable, redacted and bounded whole-call failure; contains no timestamp."""

    schema_version: Literal["v0.1"] = "v0.1"
    kind: Literal["learning_auto_collection_failure"] = "learning_auto_collection_failure"
    repository_id: RepositoryId
    reason_code: LearningAutoCollectionReason
    batch_error_code: LearningBatchErrorCode | None = None
    detail: _Detail = ""

    @model_validator(mode="after")
    def validate_reason(self) -> Self:
        is_batch = self.reason_code is LearningAutoCollectionReason.BATCH_ERROR
        if is_batch != (self.batch_error_code is not None):
            raise ValueError("only a BATCH_ERROR failure carries a batch_error_code")
        return self

    @property
    def failure_key(self) -> str:
        return digest(self.to_wire())


@dataclass(frozen=True, slots=True)
class LearningAutoCollectionResult:
    """Typed trigger outcome; never a verdict or a Task state change."""

    status: LearningAutoCollectionStatus
    processed_count: int = 0
    failed_count: int = 0
    skipped_count: int = 0
    failure: LearningAutoCollectionFailure | None = None


class LearningBatchProcessor(Protocol):
    def __call__(
        self,
        project: ProjectWorkspace,
        *,
        repository_id: str,
        store_root: Path,
        batch_size: int = ...,
        clock: Callable[[], datetime] | None = ...,
    ) -> LearningBatchResult: ...


def _safe_detail(error: BaseException) -> str:
    try:
        text = f"{type(error).__name__}: {error}"
    except Exception:  # A hostile __str__ must not escape the trigger.
        text = type(error).__name__
    return redact_text(text).text[:DETAIL_LIMIT]


def _acquire_lock(path: Path) -> int | None:
    """Return a locked descriptor, or None when another trigger holds the lock."""
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("Learning collection lock is not a regular file")
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return None
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _release_lock(descriptor: int) -> None:
    with suppress(OSError):
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    with suppress(OSError):
        os.close(descriptor)


class AutomaticLearningCollector:
    """Run one bounded L6 batch per trigger; construction performs no IO."""

    def __init__(
        self,
        store_root: Path,
        repository_id: str,
        open_project: Callable[[], ProjectWorkspace],
        *,
        batch_size: int = DEFAULT_BATCH_SIZE,
        clock: Callable[[], datetime] | None = None,
        process_batch: LearningBatchProcessor = process_learning_work_item_batch,
    ) -> None:
        self.store_root = store_root.absolute()
        self.repository_id: str = TypeAdapter(RepositoryId).validate_python(repository_id)
        self.batch_size = batch_size
        self._open_project = open_project
        self._clock = clock
        self._process_batch = process_batch

    @property
    def lock_path(self) -> Path:
        return self.store_root.parent / AUTO_COLLECTION_LOCK_NAME

    def trigger(self) -> LearningAutoCollectionResult:
        """Process at most one batch; never raises an ``Exception``."""
        try:
            return self._trigger()
        except Exception as error:
            try:
                return self._fail(LearningAutoCollectionReason.UNEXPECTED_ERROR, error)
            except Exception:
                return LearningAutoCollectionResult(status=LearningAutoCollectionStatus.FAILED)

    def list_failures(self) -> tuple[LearningAutoCollectionFailure, ...]:
        """Read-only view of recorded whole-call failures."""
        if not self.store_root.is_dir():
            return ()
        return KnowledgeRecordStore(self.store_root, read_only=True).list(
            AUTO_COLLECTION_FAILURES_NAMESPACE,
            LearningAutoCollectionFailure,
            limit=MAX_LISTED_FAILURES,
        )

    def _trigger(self) -> LearningAutoCollectionResult:
        if not self.store_root.is_dir():
            # No L5 work item was ever registered for this Repository.
            return LearningAutoCollectionResult(status=LearningAutoCollectionStatus.PROCESSED)
        try:
            lock = _acquire_lock(self.lock_path)
        except OSError as error:
            return self._fail(LearningAutoCollectionReason.STORE_ERROR, error)
        if lock is None:
            return LearningAutoCollectionResult(status=LearningAutoCollectionStatus.BUSY)
        try:
            return self._process_locked()
        finally:
            _release_lock(lock)

    def _process_locked(self) -> LearningAutoCollectionResult:
        reason = LearningAutoCollectionReason
        try:
            project = self._open_project()
        except Exception as error:
            return self._fail(reason.PROJECT_UNAVAILABLE, error)
        try:
            result = self._process_batch(
                project,
                repository_id=self.repository_id,
                store_root=self.store_root,
                batch_size=self.batch_size,
                clock=self._clock,
            )
        except LearningBatchError as error:
            return self._fail(reason.BATCH_ERROR, error, batch_error_code=error.code)
        except (KnowledgeError, OSError) as error:
            return self._fail(reason.STORE_ERROR, error)
        except Exception as error:
            return self._fail(reason.UNEXPECTED_ERROR, error)
        return LearningAutoCollectionResult(
            status=LearningAutoCollectionStatus.PROCESSED,
            processed_count=len(result.processed),
            failed_count=len(result.failed),
            skipped_count=len(result.skipped),
        )

    def _fail(
        self,
        reason: LearningAutoCollectionReason,
        error: BaseException,
        *,
        batch_error_code: LearningBatchErrorCode | None = None,
    ) -> LearningAutoCollectionResult:
        failure = LearningAutoCollectionFailure(
            repository_id=self.repository_id,
            reason_code=reason,
            batch_error_code=batch_error_code,
            detail=_safe_detail(error),
        )
        self._record(failure)
        return LearningAutoCollectionResult(
            status=LearningAutoCollectionStatus.FAILED, failure=failure
        )

    def _record(self, failure: LearningAutoCollectionFailure) -> None:
        with suppress(Exception):  # Diagnostics never become a new failure point.
            records = KnowledgeRecordStore(self.store_root)
            key = failure.failure_key
            if (
                records.find(AUTO_COLLECTION_FAILURES_NAMESPACE, key, LearningAutoCollectionFailure)
                is None
            ):
                records.put(AUTO_COLLECTION_FAILURES_NAMESPACE, key, failure)


def optional_learning_collector(
    store_root: Path,
    *,
    open_team: Callable[[], TeamWorkspace],
    team_id: str,
    project_id: str,
    repository_id: str,
    task_id: str,
    enabled: bool = True,
) -> AutomaticLearningCollector | None:
    """Return a collector bound like ``optional_learning_registrar``, or None.

    The scope check is exactly the registrar's: an invalid owning identity yields
    no collector. Construction performs no IO; the Project is opened lazily from
    the composition root's Team only when a trigger acquires the lock.
    """
    if not enabled:
        return None
    if (
        optional_learning_registrar(
            store_root,
            team_id=team_id,
            project_id=project_id,
            repository_id=repository_id,
            task_id=task_id,
        )
        is None
    ):
        return None

    def open_project() -> ProjectWorkspace:
        return ProjectWorkspaceRegistry(open_team()).open(project_id)

    try:
        return AutomaticLearningCollector(store_root, repository_id, open_project)
    except ValueError:
        return None


__all__ = [
    "AUTO_COLLECTION_FAILURES_NAMESPACE",
    "AUTO_COLLECTION_LOCK_NAME",
    "AutomaticLearningCollector",
    "LearningAutoCollectionFailure",
    "LearningAutoCollectionReason",
    "LearningAutoCollectionResult",
    "LearningAutoCollectionStatus",
    "LearningBatchProcessor",
    "optional_learning_collector",
]
