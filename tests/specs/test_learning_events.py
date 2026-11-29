"""Learning collection events have deterministic, tamper-evident, owned identities."""

import hashlib
import json
import runpy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from ai_software_engineer.learning_events import (
    LEARNING_EVENT_BINDING_FIELDS,
    LearningCollectionEvent,
    LearningEventScopeMismatch,
    TaskOwnership,
    derive_learning_event_id,
    verify_task_scope,
)

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = ROOT / "schemas" / "learning-collection-event.schema.json"
SYNC_SCRIPT = ROOT / "scripts" / "sync-learning-collection-event-schema.py"

_SCOPE_FIELDS = ("team_id", "project_id", "repository_id", "task_id")


def _digest(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _bindings() -> dict[str, str]:
    return {
        "team_id": "team_alpha",
        "project_id": "project_alpha",
        "repository_id": "repository_alpha",
        "task_id": "task_alpha",
        "run_id": "run_alpha",
        "role": "qa",
        "artifact_id": "art_qa_alpha",
        "artifact_sha256": _digest("artifact-alpha"),
        "source_revision": _digest("revision-alpha")[:40],
        "observation_id": "finding-001",
    }


def _independent_event_id(bindings: dict[str, str]) -> str:
    canonical = json.dumps(bindings, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "learning_event_" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _wire(**overrides: str) -> dict[str, str]:
    bindings = _bindings()
    payload = {"schema_version": "v0.1", **bindings, "event_id": _independent_event_id(bindings)}
    payload.update(overrides)
    return payload


def _ownership(**overrides: str) -> TaskOwnership:
    bindings = _bindings()
    values = {name: bindings[name] for name in _SCOPE_FIELDS}
    values.update(overrides)
    return TaskOwnership.model_validate(values)


_ALTERNATES: dict[str, str] = {
    "team_id": "team_beta",
    "project_id": "project_beta",
    "repository_id": "repository_beta",
    "task_id": "task_beta",
    "run_id": "run_beta",
    "role": "reviewer",
    "artifact_id": "art_review_beta",
    "artifact_sha256": _digest("artifact-beta"),
    "source_revision": _digest("revision-beta"),
    "observation_id": "finding-002",
}


def test_learning_event_valid_construction() -> None:
    bindings = _bindings()
    event = LearningCollectionEvent.create(**bindings)

    assert event.schema_version == "v0.1"
    for name, value in bindings.items():
        assert getattr(event, name) == value
    assert event.event_id == _independent_event_id(bindings)
    assert LearningCollectionEvent.model_validate(event.model_dump(mode="json")) == event
    with pytest.raises(ValidationError):
        event.observation_id = "finding-999"


def test_learning_event_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError):
        LearningCollectionEvent.model_validate({**_wire(), "created_at": "2026-11-29T00:00:00Z"})
    with pytest.raises(ValidationError):
        TaskOwnership.model_validate({**_ownership().model_dump(), "run_id": "run_alpha"})


def test_learning_event_id_deterministic() -> None:
    bindings = _bindings()
    reordered = dict(reversed(list(bindings.items())))
    first = LearningCollectionEvent.create(**bindings)
    second = LearningCollectionEvent.create(**bindings)
    third = LearningCollectionEvent.create(**reordered)

    assert first.event_id == second.event_id == third.event_id
    assert derive_learning_event_id(bindings) == derive_learning_event_id(reordered)
    assert first.event_id == _independent_event_id(bindings)


def test_learning_event_id_ignores_non_binding_fields() -> None:
    assert set(LEARNING_EVENT_BINDING_FIELDS) == set(_bindings())
    assert "schema_version" not in LEARNING_EVENT_BINDING_FIELDS
    assert "event_id" not in LEARNING_EVENT_BINDING_FIELDS


@pytest.mark.parametrize("field", LEARNING_EVENT_BINDING_FIELDS)
def test_learning_event_id_sensitive_to_each_binding_field(field: str) -> None:
    baseline = LearningCollectionEvent.create(**_bindings())
    changed_bindings = {**_bindings(), field: _ALTERNATES[field]}
    changed = LearningCollectionEvent.create(**changed_bindings)

    assert getattr(changed, field) == _ALTERNATES[field]
    assert changed.event_id != baseline.event_id
    assert changed.event_id == _independent_event_id(changed_bindings)


@pytest.mark.parametrize("field", LEARNING_EVENT_BINDING_FIELDS)
def test_learning_event_rejects_mismatched_event_id(field: str) -> None:
    stale = _wire(**{field: _ALTERNATES[field]})
    with pytest.raises(ValidationError, match="event_id does not match"):
        LearningCollectionEvent.model_validate(stale)

    forged = _wire(event_id="learning_event_" + _digest("forged"))
    with pytest.raises(ValidationError, match="event_id does not match"):
        LearningCollectionEvent.model_validate(forged)

    with pytest.raises(ValidationError):
        LearningCollectionEvent.model_validate(_wire(event_id=_digest("unprefixed")))


_REQUIRED_FIELDS = ("schema_version", *LEARNING_EVENT_BINDING_FIELDS, "event_id")


@pytest.mark.parametrize("field", _REQUIRED_FIELDS)
@pytest.mark.parametrize("mode", ["missing", "empty", "blank", "padded"])
def test_learning_event_rejects_missing_or_empty_fields(field: str, mode: str) -> None:
    payload = _wire()
    if mode == "missing":
        del payload[field]
    elif mode == "empty":
        payload[field] = ""
    elif mode == "blank":
        payload[field] = "   "
    else:
        payload[field] = f" {payload[field]} "
    with pytest.raises(ValidationError):
        LearningCollectionEvent.model_validate(payload)


@pytest.mark.parametrize("value", ["", "   ", " finding-001", "finding-001 ", "x" * 257])
def test_learning_event_create_rejects_invalid_observation_id(value: str) -> None:
    with pytest.raises(ValidationError):
        LearningCollectionEvent.create(**{**_bindings(), "observation_id": value})


@pytest.mark.parametrize(
    "value",
    [
        _digest("short")[:63],
        _digest("long") + "a",
        "g" + _digest("nonhex")[1:],
        _digest("upper").upper(),
        "A" + _digest("mixed")[1:],
    ],
)
def test_learning_event_rejects_invalid_artifact_sha(value: str) -> None:
    with pytest.raises(ValidationError):
        LearningCollectionEvent.create(**{**_bindings(), "artifact_sha256": value})


@pytest.mark.parametrize(
    "role",
    ["manager", "product", "designer", "planner", "orchestrator", "", "Coder", "QA", "REVIEWER"],
)
def test_learning_event_rejects_invalid_role(role: str) -> None:
    with pytest.raises(ValidationError):
        LearningCollectionEvent.create(**{**_bindings(), "role": role})


@pytest.mark.parametrize("role", ["coder", "qa", "reviewer"])
def test_learning_event_accepts_delivery_roles(role: str) -> None:
    assert LearningCollectionEvent.create(**{**_bindings(), "role": role}).role == role


@pytest.mark.parametrize(
    "revision",
    [
        "z" * 40,
        _digest("r39")[:39],
        _digest("r41")[:41],
        _digest("upper")[:40].upper(),
        _digest("r63")[:63],
        "main",
    ],
)
def test_learning_event_rejects_invalid_source_revision(revision: str) -> None:
    with pytest.raises(ValidationError):
        LearningCollectionEvent.create(**{**_bindings(), "source_revision": revision})

    for valid in (_digest("sha1")[:40], _digest("sha256")):
        event = LearningCollectionEvent.create(**{**_bindings(), "source_revision": valid})
        assert event.source_revision == valid


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("project_id", "project_beta"),
        ("repository_id", "repository_beta"),
        ("task_id", "task_beta"),
        ("team_id", "team_beta"),
    ],
)
def test_learning_event_rejects_cross_project_task(field: str, value: str) -> None:
    event = LearningCollectionEvent.create(**_bindings())
    with pytest.raises(LearningEventScopeMismatch) as raised:
        verify_task_scope(event, _ownership(**{field: value}))
    assert raised.value.fields == (field,)
    assert field in str(raised.value)


def test_learning_event_rejects_multiple_scope_mismatches() -> None:
    event = LearningCollectionEvent.create(**_bindings())
    ownership = _ownership(project_id="project_beta", repository_id="repository_beta")
    with pytest.raises(LearningEventScopeMismatch) as raised:
        verify_task_scope(event, ownership)
    assert raised.value.fields == ("project_id", "repository_id")


def test_learning_event_accepts_matching_task_scope() -> None:
    event = LearningCollectionEvent.create(**_bindings())
    assert verify_task_scope(event, _ownership()) is event


def _render_schema() -> str:
    namespace = runpy.run_path(str(SYNC_SCRIPT))
    rendered = namespace["render_schema"]()
    assert isinstance(rendered, str)
    return rendered


def _validator() -> Draft202012Validator:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def test_learning_event_schema_matches_model() -> None:
    rendered = _render_schema()
    assert SCHEMA_PATH.read_text(encoding="utf-8") == rendered
    assert rendered == _render_schema()
    schema = json.loads(rendered)
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(_REQUIRED_FIELDS)
    assert set(schema["properties"]) == set(_REQUIRED_FIELDS)


def test_learning_event_schema_validates_wire_examples() -> None:
    validator = _validator()
    event = LearningCollectionEvent.create(**_bindings())
    assert list(validator.iter_errors(event.model_dump(mode="json"))) == []

    invalid_payloads = [
        _wire(artifact_sha256=_digest("short")[:63]),
        _wire(artifact_sha256=_digest("upper").upper()),
        _wire(role="manager"),
        _wire(role="QA"),
        {**_wire(), "created_at": "2026-11-29T00:00:00Z"},
        _wire(source_revision="main"),
        _wire(observation_id=" finding-001"),
    ]
    for payload in invalid_payloads:
        assert list(validator.iter_errors(payload)) != [], payload

    # JSON Schema constrains shape only: a well-formed but mismatched event_id passes
    # the schema, and only the Pydantic model rejects it.
    forged = _wire(event_id="learning_event_" + _digest("forged"))
    assert list(validator.iter_errors(forged)) == []
    with pytest.raises(ValidationError, match="event_id does not match"):
        LearningCollectionEvent.model_validate(forged)


def test_project_learning_existing_behavior_unchanged() -> None:
    learning_source = (ROOT / "src" / "ai_software_engineer" / "learning.py").read_text(
        encoding="utf-8"
    )
    assert "learning_events" not in learning_source
    assert "LearningCollectionEvent" not in learning_source
