"""Durable, append-only storage of human-approved Coder write-scope grants."""

from __future__ import annotations

from pathlib import Path

from ai_software_engineer.domain.coder_scope import (
    CODER_SCOPE_GRANT_NAMESPACE,
    CoderScopeGrant,
    coder_scope_progress_floor,
    granted_coder_paths,
)
from ai_software_engineer.domain.continuation import task_intent_sha256
from ai_software_engineer.domain.task import Task
from ai_software_engineer.knowledge.store import KnowledgeRecordStore

GRANT_STORE_DIRECTORY = "delivery-waits"


def read_coder_scope_grants(records: KnowledgeRecordStore) -> tuple[CoderScopeGrant, ...]:
    grants = records.list(CODER_SCOPE_GRANT_NAMESPACE, CoderScopeGrant)
    for grant in grants:
        grant.validate_integrity()
    return grants


def put_coder_scope_grant(records: KnowledgeRecordStore, grant: CoderScopeGrant) -> CoderScopeGrant:
    grant.validate_integrity()
    existing = records.find(CODER_SCOPE_GRANT_NAMESPACE, grant.resolution_sha256, CoderScopeGrant)
    if existing is not None:
        existing.validate_integrity()
        # A replayed decision reuses the original grant; it never widens or rewrites it.
        if existing.model_dump(mode="json", exclude={"approved_at", "grant_sha256"}) != (
            grant.model_dump(mode="json", exclude={"approved_at", "grant_sha256"})
        ):
            raise ValueError("Coder 范围批准已有不同的精确记录, 原记录保留")
        return existing
    return records.put(CODER_SCOPE_GRANT_NAMESPACE, grant.resolution_sha256, grant)


def _store(state_root: Path) -> KnowledgeRecordStore | None:
    root = state_root / GRANT_STORE_DIRECTORY
    if not root.is_dir():
        return None
    return KnowledgeRecordStore(root, read_only=True)


def task_coder_scope_paths(state_root: Path, task: Task) -> tuple[str, ...]:
    """Exact approved additional Coder write paths for this Task intent."""
    store = _store(state_root)
    if store is None:
        return ()
    return granted_coder_paths(
        read_coder_scope_grants(store),
        task_id=task.id,
        task_intent_sha256=task_intent_sha256(task),
    )


def effective_coder_allowed_paths(state_root: Path, task: Task) -> tuple[str, ...]:
    """The single source of a Coder's write scope: frozen paths plus exact grants.

    Runtime permissions are compiled from this, and every recovery check compares
    a recorded run's permissions against it, so an approved scope can never be
    accepted in one place and refused in another.
    """
    allowed = task.constraints.allowed_paths if task.constraints is not None else ()
    granted = task_coder_scope_paths(state_root, task)
    return (*allowed, *(path for path in granted if path not in allowed))


def task_coder_scope_floor(state_root: Path, task: Task) -> int | None:
    store = _store(state_root)
    if store is None:
        return None
    return coder_scope_progress_floor(
        read_coder_scope_grants(store),
        task_id=task.id,
        task_intent_sha256=task_intent_sha256(task),
    )


__all__ = [
    "GRANT_STORE_DIRECTORY",
    "effective_coder_allowed_paths",
    "put_coder_scope_grant",
    "read_coder_scope_grants",
    "task_coder_scope_floor",
    "task_coder_scope_paths",
]
