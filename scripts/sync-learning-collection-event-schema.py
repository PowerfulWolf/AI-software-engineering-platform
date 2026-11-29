"""Generate the Learning collection event JSON Schema from its Pydantic model.

The schema only constrains field shapes. The cross-field rule that ``event_id``
equals the hash of the binding fields is enforced only by the Pydantic model.
Running this script repeatedly is idempotent: it writes only when content changes.
"""

import json
from pathlib import Path

from ai_software_engineer.learning_events import LearningCollectionEvent

SCHEMA_PATH = (
    Path(__file__).resolve().parents[1] / "schemas" / "learning-collection-event.schema.json"
)


def render_schema() -> str:
    """Return the canonical committed schema text for LearningCollectionEvent."""
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://ai-software-engineer.local/schemas/learning-collection-event.schema.json",
        **LearningCollectionEvent.model_json_schema(),
    }
    return json.dumps(schema, ensure_ascii=False, indent=2) + "\n"


def main() -> None:
    rendered = render_schema()
    current = SCHEMA_PATH.read_text(encoding="utf-8") if SCHEMA_PATH.exists() else None
    if current != rendered:
        SCHEMA_PATH.write_text(rendered, encoding="utf-8")


if __name__ == "__main__":
    main()
