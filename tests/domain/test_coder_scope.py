"""Exact Coder scope requests parse safely and grants bind one Task intent."""

from datetime import UTC, datetime, timedelta

import pytest

from ai_software_engineer.domain.coder_scope import (
    CoderScopeGrant,
    CoderScopeRequestEvidence,
    CoderScopeRequestRejected,
    coder_scope_progress_floor,
    granted_coder_paths,
    parse_coder_scope_request,
)

NOW = datetime(2026, 11, 29, tzinfo=UTC)


def test_parse_reads_exact_paths_and_reason() -> None:
    paths, reason = parse_coder_scope_request(
        (
            "Finish the console card",
            "SCOPE_REQUEST: src/a/invocation.py, src/b/retry.py,src/c/codex_cli.py - "
            "Capture and seal exact typed stops",
            "SCOPE_REQUEST: src/b/retry.py, `docs/x.md` - second",
        )
    )
    assert paths == ("src/a/invocation.py", "src/b/retry.py", "src/c/codex_cli.py", "docs/x.md")
    assert reason == "Capture and seal exact typed stops"


def test_parse_without_request_is_empty() -> None:
    assert parse_coder_scope_request(("continue the work",)) == ((), "")


@pytest.mark.parametrize(
    "path",
    ["/etc/passwd", "../outside.py", "src/**", "src/*.py", ".trellis/spec/a.md", "a//b.py", "."],
)
def test_parse_rejects_unsafe_paths(path: str) -> None:
    with pytest.raises(CoderScopeRequestRejected):
        parse_coder_scope_request((f"SCOPE_REQUEST: {path} - reason",))


def test_parse_limits_path_count() -> None:
    many = ", ".join(f"src/file_{index}.py" for index in range(9))
    with pytest.raises(CoderScopeRequestRejected):
        parse_coder_scope_request((f"SCOPE_REQUEST: {many} - too many",))


def _request(
    *, task_id: str = "task_scope_001", checkpoint: int = 4, paths: tuple[str, ...] = ("src/a.py",)
) -> CoderScopeRequestEvidence:
    return CoderScopeRequestEvidence(
        task_id=task_id,
        work_item_id="work_scope_001",
        progress_artifact_id="art_progress_scope",
        progress_sha256="a" * 64,
        progress_checkpoint_sequence=checkpoint,
        requested_paths=paths,
        stalled_task_revision=15,
    )


def _grant(request: CoderScopeRequestEvidence, *, intent: str = "b" * 64, at: datetime = NOW):
    return CoderScopeGrant.seal(
        task_id=request.task_id,
        task_intent_sha256=intent,
        request=request,
        approved_by="operator_local",
        resolution_sha256="c" * 64,
        approved_at=at,
    )


def test_grants_union_only_matching_task_intent() -> None:
    first = _grant(_request(paths=("src/a.py", "src/b.py")))
    later = _grant(_request(checkpoint=6, paths=("src/b.py", "src/c.py")), at=NOW + timedelta(1))
    other_intent = _grant(_request(paths=("src/x.py",)), intent="d" * 64)
    other_task = _grant(_request(task_id="task_scope_002", paths=("src/y.py",)))
    grants = (later, other_task, first, other_intent)
    assert granted_coder_paths(grants, task_id="task_scope_001", task_intent_sha256="b" * 64) == (
        "src/a.py",
        "src/b.py",
        "src/c.py",
    )
    assert (
        coder_scope_progress_floor(grants, task_id="task_scope_001", task_intent_sha256="b" * 64)
        == 6
    )
    assert (
        coder_scope_progress_floor((), task_id="task_scope_001", task_intent_sha256="b" * 64)
        is None
    )


def test_grant_integrity_detects_tampering() -> None:
    grant = _grant(_request())
    grant.validate_integrity()
    tampered = grant.model_copy(update={"approved_by": "someone_else"})
    with pytest.raises(ValueError, match="digest"):
        tampered.validate_integrity()


def test_request_rejects_glob_paths_even_when_constructed_directly() -> None:
    with pytest.raises(ValueError):
        _request(paths=("src/*.py",))
