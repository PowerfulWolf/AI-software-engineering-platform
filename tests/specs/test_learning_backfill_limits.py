"""L9 bounded Learning backfill boundary cases: limit=1, out-of-range limits, empty Repository,
remaining_count progression and legacy audit compatibility.

Fixtures are reused by import only (FakeQueue from test_learning_work_items; Env/_env/_report
from test_learning_auto_collection; helper functions and CountingQueue from
test_learning_collection_switch). No fake classes are redefined and no test_* name is imported.

Production facts asserted here:
* ``LearningBackfillResult`` and new ``LearningBackfillAudit`` records carry a non-negative
  ``remaining_count`` with ``remaining == (remaining_count > 0)``.
* Legacy audits without ``remaining_count`` read back as ``None`` with an unchanged wire form
  and ``audit_key``; reading never rewrites the store.
* An empty Repository still records one empty audit (``backfilled=()``, ``skipped=()``),
  deduplicated by its content digest on repeated identical calls.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ai_software_engineer.knowledge.models import digest
from ai_software_engineer.knowledge.store import KnowledgeRecordStore
from ai_software_engineer.learning_backfill import (
    BACKFILL_AUDITS_NAMESPACE,
    MAX_BACKFILL_LIMIT,
    LearningBackfillAudit,
    LearningBackfillResult,
    backfill_learning_work_items,
    list_learning_backfill_audits,
)
from ai_software_engineer.learning_work_items import LearningWorkItemStore
from tests.domain.factories import make_qa_artifact
from tests.specs.test_learning_auto_collection import Env, _env, _proposal_dirs, _report
from tests.specs.test_learning_collection_switch import (
    CountingQueue,
    _backfill,
    _historical,
    _items,
    _tree,
)
from tests.specs.test_learning_work_items import FakeQueue


def _audits(env: Env) -> tuple[Any, ...]:
    return list_learning_backfill_audits(LearningWorkItemStore(env.store_root))


def _backfill_tasks(
    env: Env, queue: FakeQueue, task_ids: list[str], **kwargs: Any
) -> LearningBackfillResult:
    # The shared _backfill helper eagerly reads env.reports[0] for its default task_ids,
    # which is unavailable for an empty Repository; call the production API directly.
    return backfill_learning_work_items(
        LearningWorkItemStore(env.store_root),
        team_id=env.project.manifest.team_id,
        project_id=env.project.manifest.project_id,
        repository_id=env.repository_id,
        task_ids=task_ids,
        queue=queue,
        artifacts=env.artifacts,
        **kwargs,
    )


def _three_pending(env: Env, queue: FakeQueue) -> dict[str, Any]:
    reports = [_report(env, "obs_a", "obs_b"), _report(env, "obs_c"), _report(env, "obs_d")]
    for report in reports:
        _historical(env, queue, report)
    return {report.artifact_id: report for report in reports}


def test_backfill_limit_one_processes_single_report(tmp_path: Path) -> None:
    env = _env(tmp_path)
    queue = FakeQueue()
    reports = _three_pending(env, queue)

    result = _backfill(env, queue, limit=1)

    assert len(result.backfilled) == 1
    (entry,) = result.backfilled
    assert entry.artifact_id in reports
    report = reports[entry.artifact_id]
    assert entry.task_id == report.task_id
    observation_count = len(report.content.project_observations)
    assert len(entry.registered_work_item_ids) == observation_count
    assert len(set(entry.registered_work_item_ids)) == observation_count
    assert sorted(entry.registered_work_item_ids) == _items(env)
    assert entry.existing_work_item_ids == ()
    assert result.remaining is True
    assert result.remaining_count == 2
    assert result.limit == 1
    assert result.already_registered_count == 0
    assert result.skipped == ()

    (audit,) = _audits(env)
    assert audit.limit == 1
    assert audit.backfilled == result.backfilled
    assert audit.remaining is True
    assert audit.remaining_count == 2
    assert audit.to_wire()["remaining_count"] == 2
    assert audit.already_registered_count == 0
    assert audit.repository_id == env.repository_id


def test_backfill_remaining_count_reaches_zero_when_all_processed(tmp_path: Path) -> None:
    env = _env(tmp_path)
    queue = FakeQueue()
    _three_pending(env, queue)

    counts = []
    flags = []
    for _ in range(3):
        result = _backfill(env, queue, limit=1)
        assert len(result.backfilled) == 1
        counts.append(result.remaining_count)
        flags.append(result.remaining)
    assert counts == [2, 1, 0]
    assert flags == [True, True, False]
    items_after = _items(env)
    assert len(items_after) == 4

    rerun = _backfill(env, queue, limit=1)
    assert rerun.backfilled == ()
    assert rerun.remaining is False
    assert rerun.remaining_count == 0
    assert rerun.already_registered_count == 3
    assert _items(env) == items_after

    audits = _audits(env)
    assert len(audits) == 4
    assert sorted(audit.remaining_count for audit in audits) == [0, 0, 1, 2]
    for audit in audits:
        assert audit.remaining_count is not None
        assert audit.remaining == (audit.remaining_count > 0)


@pytest.mark.parametrize("limit", (0, -1, MAX_BACKFILL_LIMIT + 1))
def test_backfill_rejects_out_of_range_limit_without_writes(tmp_path: Path, limit: int) -> None:
    env = _env(tmp_path)
    queue = CountingQueue()
    _historical(env, queue, _report(env, "obs_limit"))
    store = LearningWorkItemStore(env.store_root)
    reads = queue.reads
    state = _tree(env.store_root.parent)
    artifacts = _tree(env.artifacts_root)

    with pytest.raises(ValueError):
        backfill_learning_work_items(
            store,
            team_id=env.project.manifest.team_id,
            project_id=env.project.manifest.project_id,
            repository_id=env.repository_id,
            task_ids=[env.reports[0].task_id],
            queue=queue,
            artifacts=env.artifacts,
            limit=limit,
        )

    assert queue.reads == reads
    assert _tree(env.store_root.parent) == state
    assert _tree(env.artifacts_root) == artifacts
    assert _items(env) == []
    assert list_learning_backfill_audits(store) == ()


def test_backfill_empty_repository_returns_empty_audit(tmp_path: Path) -> None:
    env = _env(tmp_path)
    queue = FakeQueue()
    assert env.reports == []
    task_ids = [make_qa_artifact().task_id]
    artifacts_before = _tree(env.artifacts_root)
    proposals_before = _tree(env.proposals_root)

    result = _backfill_tasks(env, queue, task_ids)

    assert result.backfilled == ()
    assert result.skipped == ()
    assert result.already_registered_count == 0
    assert result.remaining is False
    assert result.remaining_count == 0
    assert _items(env) == []
    assert _proposal_dirs(env) == []
    assert _tree(env.proposals_root) == proposals_before
    assert _tree(env.artifacts_root) == artifacts_before

    again = _backfill_tasks(env, queue, task_ids)
    assert again == result
    audits = _audits(env)
    assert len(audits) <= 1
    for audit in audits:
        assert audit.backfilled == ()
        assert audit.skipped == ()
        assert audit.remaining is False
        assert audit.remaining_count == 0
        assert audit.already_registered_count == 0
    assert _items(env) == []
    assert _proposal_dirs(env) == []
    assert _tree(env.artifacts_root) == artifacts_before


def test_backfill_reads_legacy_audit_without_remaining_count(tmp_path: Path) -> None:
    env = _env(tmp_path)
    legacy_wire: dict[str, Any] = {
        "schema_version": "v0.1",
        "kind": "learning_backfill_audit",
        "repository_id": env.repository_id,
        "limit": 1,
        "backfilled": [],
        "skipped": [],
        "skipped_overflow_count": 0,
        "already_registered_count": 0,
        "remaining": True,
    }
    legacy_key = digest(legacy_wire)
    legacy = LearningBackfillAudit.model_validate(legacy_wire)
    KnowledgeRecordStore(env.store_root).put(BACKFILL_AUDITS_NAMESPACE, legacy_key, legacy)
    before = _tree(env.store_root)

    (audit,) = _audits(env)

    assert audit.remaining_count is None
    assert audit.remaining is True
    assert audit.to_wire() == legacy_wire
    assert "remaining_count" not in audit.to_wire()
    assert audit.audit_key == legacy_key
    assert _tree(env.store_root) == before

    with pytest.raises(ValueError):
        LearningBackfillAudit.model_validate({**legacy_wire, "remaining_count": 0})
