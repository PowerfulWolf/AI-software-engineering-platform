"""Bounded view of a role context for knowledge consultation calls.

Knowledge intent and assessment calls only need to know *what the role is working
on* in order to choose queries and judge evidence. Sending the full role context
(often tens of thousands of tokens of repository files) to both calls doubled the
cost of every role run. The view keeps each section's identity and integrity
metadata, plus a short excerpt for the first sections, within a fixed budget.
"""

from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256

from ai_software_engineer.context import ContextBundle

CONTEXT_VIEW_VERSION = "knowledge-context-view-v1"
SECTION_EXCERPT_CHARS = 1_500
TOTAL_EXCERPT_CHARS = 12_000


def knowledge_context_view(context: ContextBundle) -> dict[str, object]:
    """Return section metadata for every section and bounded excerpts, highest priority first."""
    remaining = TOTAL_EXCERPT_CHARS
    sections: list[dict[str, object]] = []
    for section in sorted(context.sections, key=lambda item: item.priority):
        excerpt = section.content[: min(SECTION_EXCERPT_CHARS, remaining)] if remaining else ""
        remaining -= len(excerpt)
        sections.append(
            {
                "name": section.name,
                "uri": section.uri,
                "sha256": section.sha256,
                "tokens": section.tokens,
                "priority": section.priority,
                "excerpt": excerpt,
                "excerpt_complete": len(excerpt) == len(section.content) and not section.truncated,
            }
        )
    return {
        "view": CONTEXT_VIEW_VERSION,
        "context_id": context.context_id,
        "task_id": context.task_id,
        "role": context.role.value,
        "source_revision": context.source_revision,
        "used_input_tokens": context.budget.used_input_tokens,
        "sections": sections,
    }


def delivery_consultation_inputs(
    task_wire: Mapping[str, object], context: ContextBundle
) -> tuple[dict[str, object], dict[str, object]]:
    """Return the current and the pre-v0.1.76 Delivery consultation inputs, in that order.

    Consultations sealed before the bounded view carried the full context; checks that
    re-derive a sealed ``input_sha256`` must accept either form, and nothing else.
    """
    return (
        {"task": dict(task_wire), "context": knowledge_context_view(context)},
        {"task": dict(task_wire), "context": context.to_wire()},
    )


CONSULTATION_STRING_CHARS = 4_000
CONSULTATION_TOTAL_CHARS = 60_000


def bounded_consultation_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """Return a deterministic copy of a role payload with long text values cut down.

    Upstream roles hand their whole stage input to the knowledge calls. Requirement
    text and approved documents are short; repository context and earlier artifacts
    can be very long. Each long string keeps its head, its length and its digest, so
    the knowledge calls still see what the text is about and which exact text it was.
    """
    budget = [CONSULTATION_TOTAL_CHARS]

    def bound(value: object) -> object:
        if isinstance(value, str):
            limit = min(CONSULTATION_STRING_CHARS, max(budget[0], 200))
            if len(value) <= limit:
                budget[0] -= len(value)
                return value
            budget[0] -= limit
            return (
                value[:limit]
                + f"\n…[knowledge view: {len(value) - limit} more characters omitted;"
                + f" sha256={sha256(value.encode()).hexdigest()}]"
            )
        if isinstance(value, Mapping):
            return {str(key): bound(item) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return [bound(item) for item in value]
        return value

    return {str(key): bound(item) for key, item in payload.items()}
