"""Generate the L6/L7 Learning batch record JSON Schemas from their Pydantic models.

The schemas only constrain field shapes. Cross-field rules (for example that an
outcome's ``event_id`` equals its ``work_item_id``, that cursors form a
contiguous hash chain, or that only a BATCH_ERROR auto-collection failure carries
a ``batch_error_code``) are enforced only by the Python models and store.
Running this script repeatedly is idempotent: it writes only when content changes.
``--check`` never writes and exits 1 when any committed schema has drifted.
"""

import json
import sys
from collections.abc import Sequence
from pathlib import Path

from ai_software_engineer.domain.model import DomainModel
from ai_software_engineer.learning_auto_collection import LearningAutoCollectionFailure
from ai_software_engineer.learning_batch import (
    LearningBatchCursor,
    LearningBatchFailure,
    LearningBatchOutcome,
)

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas"
SCHEMA_MODELS: dict[str, type[DomainModel]] = {
    "learning-batch-outcome": LearningBatchOutcome,
    "learning-batch-failure": LearningBatchFailure,
    "learning-batch-cursor": LearningBatchCursor,
    "learning-auto-collection-failure": LearningAutoCollectionFailure,
}


def schema_path(name: str) -> Path:
    return SCHEMA_DIR / f"{name}.schema.json"


def render_schema(name: str) -> str:
    """Return the canonical committed schema text for one batch record model."""
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"https://ai-software-engineer.local/schemas/{name}.schema.json",
        **SCHEMA_MODELS[name].model_json_schema(),
    }
    return json.dumps(schema, ensure_ascii=False, indent=2) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    unknown = [arg for arg in args if arg != "--check"]
    if unknown:
        print(f"unknown arguments: {' '.join(unknown)}", file=sys.stderr)
        return 2
    check = "--check" in args
    drifted: list[str] = []
    for name in SCHEMA_MODELS:
        path = schema_path(name)
        rendered = render_schema(name)
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == rendered:
            continue
        if check:
            drifted.append(path.name)
        else:
            path.write_text(rendered, encoding="utf-8")
    if drifted:
        print(f"schema drift: {', '.join(drifted)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
