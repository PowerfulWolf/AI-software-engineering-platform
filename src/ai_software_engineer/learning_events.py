"""Learning collection event identity and ownership validation.

A ``LearningCollectionEvent`` binds one sealed, re-verifiable artifact source
(Team/Project/Repository/Task/Run, delivery role, artifact identity and digest,
source revision and observation ID) to a deterministic platform-derived
``event_id``. The identity is ``learning_event_`` followed by the SHA-256 of the
canonical JSON of the ten binding fields (UTF-8, sorted keys, compact
separators, ``ensure_ascii=False``). ``schema_version`` and ``event_id`` do not
participate in the hash.

The published JSON Schema only constrains field shapes. JSON Schema cannot
express the cross-field rule that ``event_id`` equals the hash of the binding
fields; that consistency is enforced only by the Pydantic after-validator in
this module. Consumers must load events through this model, never through the
JSON Schema alone.

This module is a pure model/validation layer. It is not wired into
``learning.py``, collection, Console, scheduling or storage.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Annotated, Final, Literal, Self

from pydantic import StringConstraints, model_validator

from ai_software_engineer.domain.artifact import ArtifactId
from ai_software_engineer.domain.execution_baseline import FullGitRevision
from ai_software_engineer.domain.identity import ProjectId, RepositoryId, RunId, TeamId
from ai_software_engineer.domain.model import DomainModel
from ai_software_engineer.domain.task import TaskId

LearningEventId = Annotated[str, StringConstraints(pattern=r"^learning_event_[a-f0-9]{64}$")]
ArtifactDigest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
ObservationId = Annotated[
    str, StringConstraints(min_length=1, max_length=256, pattern=r"^\S(?:.*\S)?$")
]
LearningEventRole = Literal["coder", "qa", "reviewer"]

LEARNING_EVENT_ID_PREFIX: Final = "learning_event_"
LEARNING_EVENT_BINDING_FIELDS: Final[tuple[str, ...]] = (
    "team_id",
    "project_id",
    "repository_id",
    "task_id",
    "run_id",
    "role",
    "artifact_id",
    "artifact_sha256",
    "source_revision",
    "observation_id",
)
_SCOPE_FIELDS: Final[tuple[str, ...]] = ("team_id", "project_id", "repository_id", "task_id")


class LearningEventError(ValueError):
    """Raised when a Learning collection event cannot be trusted."""


class LearningEventScopeMismatch(LearningEventError):
    """Raised when an event's ownership differs from the authoritative Task ownership."""

    def __init__(self, fields: tuple[str, ...]) -> None:
        self.fields = fields
        super().__init__(
            "Learning event ownership does not match Task ownership: " + ", ".join(fields)
        )


def derive_learning_event_id(bindings: Mapping[str, str]) -> str:
    """Return the deterministic event ID for exactly the ten binding fields."""
    keys = set(bindings)
    expected = set(LEARNING_EVENT_BINDING_FIELDS)
    if keys != expected:
        missing = sorted(expected - keys)
        extra = sorted(keys - expected)
        raise LearningEventError(
            f"Learning event bindings must be exact; missing={missing}, extra={extra}"
        )
    payload: dict[str, str] = {}
    for name in LEARNING_EVENT_BINDING_FIELDS:
        value = bindings[name]
        if not isinstance(value, str):
            raise LearningEventError(f"Learning event binding {name} must be a string")
        payload[name] = value
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return LEARNING_EVENT_ID_PREFIX + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class LearningCollectionEvent(DomainModel):
    """Immutable, platform-identified Learning collection event."""

    schema_version: Literal["v0.1"]
    team_id: TeamId
    project_id: ProjectId
    repository_id: RepositoryId
    task_id: TaskId
    run_id: RunId
    role: LearningEventRole
    artifact_id: ArtifactId
    artifact_sha256: ArtifactDigest
    source_revision: FullGitRevision
    observation_id: ObservationId
    event_id: LearningEventId

    def bindings(self) -> dict[str, str]:
        """Return the ten binding fields that determine ``event_id``."""
        return {name: str(getattr(self, name)) for name in LEARNING_EVENT_BINDING_FIELDS}

    @model_validator(mode="after")
    def validate_event_id(self) -> Self:
        expected = derive_learning_event_id(self.bindings())
        if self.event_id != expected:
            raise ValueError("Learning event_id does not match its binding fields")
        return self

    @classmethod
    def create(
        cls,
        *,
        team_id: str,
        project_id: str,
        repository_id: str,
        task_id: str,
        run_id: str,
        role: str,
        artifact_id: str,
        artifact_sha256: str,
        source_revision: str,
        observation_id: str,
    ) -> LearningCollectionEvent:
        """Construct a validated event whose identity is derived by the platform."""
        bindings = {
            "team_id": team_id,
            "project_id": project_id,
            "repository_id": repository_id,
            "task_id": task_id,
            "run_id": run_id,
            "role": role,
            "artifact_id": artifact_id,
            "artifact_sha256": artifact_sha256,
            "source_revision": source_revision,
            "observation_id": observation_id,
        }
        return cls.model_validate(
            {
                "schema_version": "v0.1",
                **bindings,
                "event_id": derive_learning_event_id(bindings),
            }
        )


class TaskOwnership(DomainModel):
    """Authoritative Task ownership facts supplied by the caller."""

    team_id: TeamId
    project_id: ProjectId
    repository_id: RepositoryId
    task_id: TaskId


def verify_task_scope(
    event: LearningCollectionEvent, ownership: TaskOwnership
) -> LearningCollectionEvent:
    """Return ``event`` only when it matches the authoritative Task ownership.

    Ownership is never inferred from ID prefixes; every scope field is compared
    exactly against the supplied facts.
    """
    mismatched = tuple(
        name for name in _SCOPE_FIELDS if getattr(event, name) != getattr(ownership, name)
    )
    if mismatched:
        raise LearningEventScopeMismatch(mismatched)
    return event
