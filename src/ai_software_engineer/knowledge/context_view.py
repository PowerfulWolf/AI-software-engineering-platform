"""Bounded view of a role context for knowledge consultation calls.

Knowledge intent and assessment calls only need to know *what the role is working
on* in order to choose queries and judge evidence. Sending the full role context
(often tens of thousands of tokens of repository files) to both calls doubled the
cost of every role run. The view keeps each section's identity and integrity
metadata, plus a short excerpt for the first sections, within a fixed budget.
"""

from __future__ import annotations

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
