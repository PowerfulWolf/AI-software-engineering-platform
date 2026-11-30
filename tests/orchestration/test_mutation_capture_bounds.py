"""A Coder slice that regenerates large schemas must still fit its continuation capture."""

from ai_software_engineer.git.capture import MAX_CAPTURE_BYTES
from ai_software_engineer.git.mutation_capture import MAX_MUTATION_BODY_BYTES
from ai_software_engineer.orchestration.continuation_store import MAX_CONTINUATION_RECORD_BYTES


def test_aggregate_body_bound_covers_schema_regeneration_with_large_modules() -> None:
    # Six published schemas (~1.6 MB) and app.js (~0.7 MB) plus a few large modules,
    # each counted twice (before and after), stranded a real slice at the old 4 MB.
    assert MAX_MUTATION_BODY_BYTES >= 8 * MAX_CAPTURE_BYTES


def test_continuation_record_can_hold_an_escaped_full_capture() -> None:
    # JSON escaping of schema text adds ~11%; leave room for the bounded patch too.
    assert MAX_CONTINUATION_RECORD_BYTES >= int(MAX_MUTATION_BODY_BYTES * 1.5) + MAX_CAPTURE_BYTES
