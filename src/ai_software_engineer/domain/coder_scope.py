"""Exact Coder write-scope requests and their human approval records.

A stalled Coder continuation may name repository files it needs but cannot write
(``SCOPE_REQUEST: <path>[, <path>...] - <reason>`` in its progress next actions).
The request is evidence only; it grants nothing until an engineering operator
approves the exact path set. The approval is an immutable grant bound to the Task
intent and progress checkpoint. It never edits the frozen Task constraints, so
the Task intent digest and every historical verification stay unchanged.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from pathlib import PurePosixPath
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, StrictInt, StringConstraints, model_validator

from ai_software_engineer.domain.artifact import ArtifactId
from ai_software_engineer.domain.delivery_disposition import DispositionSha256
from ai_software_engineer.domain.model import DomainModel, NonEmptyStr, ensure_unique
from ai_software_engineer.domain.task import TaskId

SCOPE_REQUEST_PREFIX = "SCOPE_REQUEST:"
MAX_CODER_SCOPE_PATHS = 8
CODER_SCOPE_GRANT_NAMESPACE = "coder-scope-grants"

_GLOB = re.compile(r"[*?\[\]{}]")
_PATH_CHARS = re.compile(r"^[A-Za-z0-9._/@+-]+$")

ScopePath = Annotated[str, StringConstraints(min_length=1, max_length=300)]


class CoderScopeRequestRejected(ValueError):
    """The Coder's scope request is not an exact, safe repository path set."""


def _normalized(path: str) -> str:
    value = path.strip().strip("`'\"").strip()
    pure = PurePosixPath(value)
    if (
        not value
        or value.startswith("/")
        or "\\" in value
        or _GLOB.search(value)
        or not _PATH_CHARS.fullmatch(value)
        or any(part in {"", ".", ".."} for part in value.split("/"))
        or str(pure) != value
        or any(part.casefold() in {".git", ".trellis"} for part in pure.parts)
    ):
        raise CoderScopeRequestRejected(f"范围申请包含不安全或不精确的路径: {value[:120]}")
    return value


def parse_coder_scope_request(next_actions: Iterable[str]) -> tuple[tuple[str, ...], str]:
    """Return exact requested paths and the first stated reason, never a glob."""
    paths: list[str] = []
    reasons: list[str] = []
    for action in next_actions:
        text = action.strip()
        if not text.startswith(SCOPE_REQUEST_PREFIX):
            continue
        body = text[len(SCOPE_REQUEST_PREFIX) :]
        head, separator, reason = body.partition(" - ")
        for raw in head.split(","):
            if raw.strip():
                paths.append(_normalized(raw))
        if separator and reason.strip():
            reasons.append(reason.strip())
    unique = tuple(dict.fromkeys(paths))
    if len(unique) > MAX_CODER_SCOPE_PATHS:
        raise CoderScopeRequestRejected(
            f"一次范围申请最多 {MAX_CODER_SCOPE_PATHS} 个文件, 请拆分后重新申请"
        )
    return unique, (reasons[0][:1000] if reasons else "")


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class CoderScopeRequestEvidence(DomainModel):
    """Collector-observed request from one accepted Coder progress checkpoint."""

    kind: Literal["coder_scope_request"] = "coder_scope_request"
    schema_version: Literal["v1"] = "v1"
    task_id: TaskId
    work_item_id: NonEmptyStr
    progress_artifact_id: ArtifactId
    progress_sha256: DispositionSha256
    progress_checkpoint_sequence: Annotated[StrictInt, Field(ge=1)]
    requested_paths: Annotated[
        tuple[ScopePath, ...], Field(min_length=1, max_length=MAX_CODER_SCOPE_PATHS)
    ]
    reason: str = Field(default="", max_length=1000)
    stalled_task_revision: Annotated[StrictInt, Field(ge=1)]

    @model_validator(mode="after")
    def validate_paths(self) -> Self:
        ensure_unique(self.requested_paths, "coder scope requested paths")
        for path in self.requested_paths:
            if _normalized(path) != path:
                raise ValueError("coder scope request path is not exact")
        return self


class CoderScopeGrant(DomainModel):
    """Immutable human approval of an exact Coder write-path addition."""

    kind: Literal["coder_scope_grant"] = "coder_scope_grant"
    schema_version: Literal["v1"] = "v1"
    task_id: TaskId
    task_intent_sha256: DispositionSha256
    request: CoderScopeRequestEvidence
    approved_by: NonEmptyStr
    resolution_sha256: DispositionSha256
    approved_at: AwareDatetime
    grant_sha256: DispositionSha256

    @model_validator(mode="after")
    def validate_binding(self) -> Self:
        if self.request.task_id != self.task_id:
            raise ValueError("coder scope grant changed its Task")
        return self

    def recompute_sha256(self) -> str:
        return _digest(self.model_dump(mode="json", exclude={"grant_sha256"}))

    def validate_integrity(self) -> None:
        if self.grant_sha256 != self.recompute_sha256():
            raise ValueError("coder scope grant digest mismatch")

    @classmethod
    def seal(cls, **values: object) -> CoderScopeGrant:
        draft = cls.model_validate({**values, "grant_sha256": "0" * 64})
        return draft.model_copy(update={"grant_sha256": draft.recompute_sha256()})


def granted_coder_paths(
    grants: Iterable[CoderScopeGrant], *, task_id: str, task_intent_sha256: str
) -> tuple[str, ...]:
    """Exact approved paths for one Task intent, in approval order."""
    paths: list[str] = []
    for grant in sorted(grants, key=lambda item: (item.approved_at, item.grant_sha256)):
        grant.validate_integrity()
        if grant.task_id == task_id and grant.task_intent_sha256 == task_intent_sha256:
            paths.extend(grant.request.requested_paths)
    return tuple(dict.fromkeys(paths))


def coder_scope_progress_floor(
    grants: Iterable[CoderScopeGrant], *, task_id: str, task_intent_sha256: str
) -> int | None:
    """Latest approved progress checkpoint; stall detection restarts from it."""
    floors = [
        grant.request.progress_checkpoint_sequence
        for grant in grants
        if grant.task_id == task_id and grant.task_intent_sha256 == task_intent_sha256
    ]
    return max(floors) if floors else None


__all__ = [
    "CODER_SCOPE_GRANT_NAMESPACE",
    "MAX_CODER_SCOPE_PATHS",
    "SCOPE_REQUEST_PREFIX",
    "CoderScopeGrant",
    "CoderScopeRequestEvidence",
    "CoderScopeRequestRejected",
    "coder_scope_progress_floor",
    "granted_coder_paths",
    "parse_coder_scope_request",
]
