"""Knowledge calls receive a bounded view of the role context, not the full files."""

from datetime import UTC, datetime
from hashlib import sha256

from ai_software_engineer.context import ContextBundle, ContextSection
from ai_software_engineer.context.models import ContextBudget
from ai_software_engineer.domain import AgentRole
from ai_software_engineer.knowledge.context_view import (
    SECTION_EXCERPT_CHARS,
    TOTAL_EXCERPT_CHARS,
    knowledge_context_view,
)


def _section(name: str, content: str, priority: int) -> ContextSection:
    return ContextSection(
        name=name,
        uri=f"repo://{name}",
        sha256=sha256(content.encode()).hexdigest(),
        tokens=len(content) // 4,
        content=content,
        priority=priority,
    )


def _bundle(*sections: ContextSection) -> ContextBundle:
    return ContextBundle(
        context_id="ctx_" + "c" * 64,
        task_id="task_view",
        role=AgentRole.CODER,
        attempt=1,
        source_revision="a" * 40,
        sections=sections,
        budget=ContextBudget(
            max_input_tokens=1_000_000,
            reserved_output_tokens=10,
            used_input_tokens=sum(item.tokens for item in sections),
        ),
        built_at=datetime(2026, 11, 28, tzinfo=UTC),
    )


def test_view_keeps_every_section_identity_but_bounds_the_text() -> None:
    sections = tuple(_section(f"file_{index:02d}", "x" * 40_000, 50 + index) for index in range(20))
    view = knowledge_context_view(_bundle(_section("policy", "rules", 0), *sections))
    listed = view["sections"]
    assert isinstance(listed, list) and len(listed) == 21
    assert listed[0]["name"] == "policy" and listed[0]["excerpt_complete"] is True
    excerpts = [len(str(item["excerpt"])) for item in listed]
    assert max(excerpts) <= SECTION_EXCERPT_CHARS
    assert sum(excerpts) <= TOTAL_EXCERPT_CHARS
    assert all(item["sha256"] and item["uri"] for item in listed)
    # The full role context is roughly 800k characters; the view stays small.
    assert len(str(view)) < 40_000


def test_view_is_deterministic_for_the_same_context() -> None:
    bundle = _bundle(_section("a", "alpha", 10), _section("b", "beta", 5))
    assert knowledge_context_view(bundle) == knowledge_context_view(bundle)
    assert [item["name"] for item in knowledge_context_view(bundle)["sections"]] == ["b", "a"]


def test_consultation_payload_bounds_long_text_but_keeps_short_fields() -> None:
    from ai_software_engineer.knowledge.context_view import (
        CONSULTATION_STRING_CHARS,
        bounded_consultation_payload,
    )

    long_text = "y" * 50_000
    payload = {
        "requirement": "短需求",
        "context": {"files": [long_text, long_text], "count": 2},
        "flags": (True, None),
    }
    view = bounded_consultation_payload(payload)
    assert view["requirement"] == "短需求"
    files = view["context"]["files"]  # type: ignore[index]
    assert files[0].startswith("y" * CONSULTATION_STRING_CHARS)
    assert sha256(long_text.encode()).hexdigest() in files[0]
    assert len(str(view)) < 20_000
    assert view["context"]["count"] == 2  # type: ignore[index]
    assert view == bounded_consultation_payload(payload)


def test_delivery_consultation_inputs_keep_the_pre_view_form_for_sealed_records() -> None:
    from ai_software_engineer.knowledge.context_view import delivery_consultation_inputs

    bundle = _bundle(_section("a", "alpha" * 1_000, 10))
    current, legacy = delivery_consultation_inputs({"id": "task_view"}, bundle)
    assert current["context"] == knowledge_context_view(bundle)
    assert legacy["context"] == bundle.to_wire()
    assert current["task"] == legacy["task"] == {"id": "task_view"}
