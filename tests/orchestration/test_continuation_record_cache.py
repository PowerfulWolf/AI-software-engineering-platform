"""Verified continuation records are reused only for the identical immutable file/object."""

from ai_software_engineer.orchestration.continuation_models import (
    _already_verified,
    _mark_verified,
)
from ai_software_engineer.orchestration.continuation_store import _VerifiedRecordCache
from tests.domain.factories import make_task


def test_cache_is_bounded_lru_and_skips_oversized_records() -> None:
    cache = _VerifiedRecordCache(max_bytes=10)
    cache.put(("a",), "first", 4)
    cache.put(("b",), "second", 4)
    cache.touch(("a",))
    cache.put(("c",), "third", 4)  # evicts the least recently used: "b"
    assert cache.get(("a",)) == "first"
    assert cache.get(("b",)) is None
    assert cache.get(("c",)) == "third"
    cache.put(("huge",), "too big", 11)
    assert cache.get(("huge",)) is None
    cache.clear()
    assert cache.get(("a",)) is None


def test_verified_mark_is_per_object_and_not_inherited_by_copies() -> None:
    record = make_task()
    assert not _already_verified(record)
    _mark_verified(record)
    assert _already_verified(record)
    # An equal copy (or a tampered copy) is a different object and is verified again.
    assert not _already_verified(record.model_copy())
    assert not _already_verified(record.model_copy(update={"title": "changed"}))
