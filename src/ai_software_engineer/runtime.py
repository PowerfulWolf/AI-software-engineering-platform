"""Operator-owned runtime configuration and serial Task execution composition."""

import hashlib
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal, Protocol, Self

from pydantic import Field, StrictBool, StrictInt, StringConstraints, model_validator

from ai_software_engineer.agents import (
    AgentAdapter,
    AgentRequest,
    AgentResult,
    OpenAICompatibleAgentAdapter,
    StoredContextResolver,
)
from ai_software_engineer.agents.continuation import InterruptionRetryControl
from ai_software_engineer.agents.execution import AgentInvocationControl
from ai_software_engineer.artifacts import ArtifactStore, FileArtifactStore
from ai_software_engineer.context import ContextBudget, ContextSource, FileContextStore
from ai_software_engineer.domain import (
    AgentDefinition,
    AgentPermissions,
    AgentRole,
    ArtifactKind,
    NetworkAccess,
    Task,
    TaskStatus,
)
from ai_software_engineer.domain.agent import DELIVERY_ROLE_INPUTS
from ai_software_engineer.domain.model import DomainModel, NonEmptyStr, ensure_unique
from ai_software_engineer.domain.task import TaskId
from ai_software_engineer.evaluation import (
    CaseStartedEvent,
    EvaluatingAgentAdapter,
    EvaluationCaseId,
    EvaluationEventStore,
    FileEvaluationEventStore,
)
from ai_software_engineer.evidence import FileEvidenceStore
from ai_software_engineer.orchestration import (
    FileRunContextBuilder,
    RetryingOrchestrator,
    RetryResult,
    TaskNotRunnable,
)
from ai_software_engineer.orchestration.context import RunContextBuilder
from ai_software_engineer.orchestration.disposition_port import DeliveryFailureControl
from ai_software_engineer.orchestration.execution_baseline import (
    BaselineRunContextBuilder,
    CoderExecutionInputResolver,
)
from ai_software_engineer.orchestration.runner import DeliveryTransitionGate
from ai_software_engineer.orchestration.steps import (
    BoundedRunControl,
    RoleRunBoundary,
    RoleRunPending,
)
from ai_software_engineer.orchestration.verification_reservation import VerificationReservation
from ai_software_engineer.store import MySqlTaskRepository, SqliteTaskRepository
from ai_software_engineer.store.ports import TaskRepository

EnvVarName = Annotated[str, StringConstraints(pattern=r"^[A-Z_][A-Z0-9_]{0,127}$")]

_ROLE_INPUTS = DELIVERY_ROLE_INPUTS
_ROLE_OUTPUTS: dict[AgentRole, tuple[ArtifactKind, ...]] = {
    AgentRole.ORCHESTRATOR: (ArtifactKind.PLAN,),
    AgentRole.CODER: (ArtifactKind.CODER_PROGRESS, ArtifactKind.IMPLEMENTATION_REPORT),
    AgentRole.QA: (ArtifactKind.QA_REPORT,),
    AgentRole.REVIEWER: (ArtifactKind.REVIEW_REPORT,),
}
_DEFAULT_READ_PATHS: tuple[str, ...] = ("**",)
_DEFAULT_COMMANDS: tuple[str, ...] = ("pytest", "ruff", "git diff", "git status")


class RuntimeConfigurationError(RuntimeError):
    """Raised when operator runtime configuration cannot safely be composed."""


class RuntimePaths(DomainModel):
    """Durable roots used by one local serial runtime session."""

    database: NonEmptyStr = ".ase/state.sqlite3"
    artifacts: NonEmptyStr = "artifacts/runs"
    contexts: NonEmptyStr = "artifacts/contexts"
    evaluation_events: NonEmptyStr = "artifacts/evaluation-events"
    handoffs: NonEmptyStr = "artifacts/handoffs"
    evidence: NonEmptyStr = "artifacts/evidence"
    runs: NonEmptyStr = "artifacts/run-manifests"


class RuntimePersistence(DomainModel):
    """Select a durable TaskRepository without embedding connection secrets."""

    backend: Literal["sqlite", "mysql"] = "sqlite"
    mysql_dsn_env: EnvVarName = "ASE_MYSQL_DSN"


class RoleAgentOverride(DomainModel):
    """Optional per-role model and machine-policy overrides."""

    role: AgentRole
    agent_id: NonEmptyStr | None = None
    model: NonEmptyStr | None = None
    version: NonEmptyStr | None = None
    read_paths: tuple[NonEmptyStr, ...] | None = None
    write_paths: tuple[NonEmptyStr, ...] | None = None
    commands: tuple[NonEmptyStr, ...] | None = None
    network: NetworkAccess | None = None
    max_retries: StrictInt | None = Field(default=None, ge=0, le=5)
    timeout_seconds: StrictInt | None = Field(default=None, ge=1, le=3600)
    token_budget: StrictInt | None = Field(default=None, ge=1)


class RuntimeConfig(DomainModel):
    """Validated operator configuration; secrets remain in the process environment."""

    endpoint: NonEmptyStr
    model: NonEmptyStr
    api_key_env: EnvVarName = "OPENAI_API_KEY"
    api_key_required: StrictBool = True
    agent_version: NonEmptyStr = "v0.1"
    prompt_version: NonEmptyStr = "prompt-v0.1"
    spec_version: NonEmptyStr = "spec-v0.1"
    test_entrypoints: tuple[NonEmptyStr, ...] = ("pytest",)
    paths: RuntimePaths = RuntimePaths()
    persistence: RuntimePersistence = RuntimePersistence()
    context_sources: tuple[ContextSource, ...] = ()
    context_max_input_tokens: StrictInt = Field(default=12_000, ge=1, le=2_000_000)
    role_overrides: tuple[RoleAgentOverride, ...] = ()
    timeout_seconds: StrictInt = Field(default=600, ge=1, le=3600)
    token_budget: StrictInt = Field(default=20_000, ge=1)
    max_retries: StrictInt = Field(default=0, ge=0, le=5)

    @model_validator(mode="after")
    def validate_runtime_contract(self) -> Self:
        ensure_unique((item.role for item in self.role_overrides), "runtime role overrides")
        ensure_unique(self.test_entrypoints, "runtime test_entrypoints")
        if any(ord(character) < 32 for character in self.endpoint):
            raise ValueError("runtime endpoint cannot contain control characters")
        return self

    @classmethod
    def from_file(cls, path: str | Path) -> "RuntimeConfig":
        """Load and validate one operator configuration document."""
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.model_validate(payload)

    def agent_definitions(self) -> dict[AgentRole, AgentDefinition]:
        """Build the four deterministic role definitions used by the serial runner."""
        overrides = {item.role: item for item in self.role_overrides}
        definitions: dict[AgentRole, AgentDefinition] = {}
        for role in AgentRole:
            override = overrides.get(role)
            permissions = _permissions(role, override)
            definitions[role] = AgentDefinition(
                id=(
                    override.agent_id
                    if override and override.agent_id
                    else f"agent_{role.value}_runtime"
                ),
                role=role,
                version=(override.version if override and override.version else self.agent_version),
                model=(override.model if override and override.model else self.model),
                provider="openai-compatible",
                permissions=permissions,
                input_artifacts=_ROLE_INPUTS[role],
                output_artifacts=_ROLE_OUTPUTS[role],
                max_retries=(
                    override.max_retries
                    if override and override.max_retries is not None
                    else self.max_retries
                ),
                timeout_seconds=(
                    override.timeout_seconds
                    if override and override.timeout_seconds is not None
                    else self.timeout_seconds
                ),
                token_budget=(
                    override.token_budget
                    if override and override.token_budget is not None
                    else self.token_budget
                ),
            )
        ensure_unique((definition.id for definition in definitions.values()), "runtime agent IDs")
        return definitions


@dataclass(frozen=True, slots=True)
class RuntimeRunResult:
    """One run result plus the evaluation case identity used to record it."""

    case_id: EvaluationCaseId
    result: RetryResult


class RoleAwareAgentAdapter:
    """Route typed AgentRequests to the adapter configured for their role."""

    def __init__(self, adapters: Mapping[AgentRole, AgentAdapter]) -> None:
        self._adapters = dict(adapters)
        missing = set(AgentRole) - set(self._adapters)
        if missing:
            roles = ", ".join(sorted(role.value for role in missing))
            raise RuntimeConfigurationError(f"missing AgentAdapter for role(s): {roles}")

    def run(self, request: AgentRequest) -> AgentResult:
        """Delegate without allowing provider-specific values across the typed seam."""
        return self._adapters[request.role].run(request)


class RuntimeHumanActionRecorder(Protocol):
    """Application-owned audit bridge; never grants an Agent event-store authority."""

    def record(
        self, task: Task, case_id: EvaluationCaseId, events: EvaluationEventStore
    ) -> None: ...


class RuntimeSession:
    """Open durable stores and compose one bounded serial Task execution."""

    def __init__(
        self,
        config: RuntimeConfig,
        *,
        environment: Mapping[str, str] | None = None,
        agent_adapter: AgentAdapter | None = None,
        agent_definitions: Mapping[AgentRole, AgentDefinition] | None = None,
        repository_root: str | Path | None = None,
        context_builder: RunContextBuilder | None = None,
        transition_gate: DeliveryTransitionGate | None = None,
        human_action_recorder: RuntimeHumanActionRecorder | None = None,
        artifact_store: ArtifactStore | None = None,
        interruption_control: InterruptionRetryControl | None = None,
        delivery_failure_control: DeliveryFailureControl | None = None,
        invocation_control: AgentInvocationControl | None = None,
        coder_execution_inputs: CoderExecutionInputResolver | None = None,
        verification_reservation: VerificationReservation | None = None,
        coder_scope_floor: Callable[[Task], int | None] | None = None,
    ) -> None:
        self._config = config
        self._coder_scope_floor = coder_scope_floor
        self._context_builder = context_builder
        self._transition_gate = transition_gate
        self._human_action_recorder = human_action_recorder
        self._interruption_control = interruption_control
        self._delivery_failure_control = delivery_failure_control
        self._invocation_control = invocation_control
        self._coder_execution_inputs = coder_execution_inputs
        self._verification_reservation = verification_reservation
        self._agent_definitions = _validate_agent_definitions(
            agent_definitions if agent_definitions is not None else config.agent_definitions()
        )
        self._repository_root = _validated_repository_root(repository_root)
        self._case_model_id = _model_identity(self._agent_definitions)
        variables = environment if environment is not None else os.environ
        credential = variables.get(config.api_key_env)
        if config.api_key_required and not credential:
            raise RuntimeConfigurationError(
                f"required API key environment variable is missing: {config.api_key_env}"
            )
        self._repository = _open_task_repository(config, variables)
        self._artifact_store = artifact_store or FileArtifactStore(config.paths.artifacts)
        self._context_store = FileContextStore(config.paths.contexts)
        self._evaluation_store: EvaluationEventStore = FileEvaluationEventStore(
            config.paths.evaluation_events
        )
        self._evidence_store = FileEvidenceStore(config.paths.evidence, config.paths.runs)
        if agent_adapter is not None:
            self._agent_adapter = agent_adapter
        else:
            resolver = StoredContextResolver(self._context_store, self._artifact_store)
            self._agent_adapter = RoleAwareAgentAdapter(
                {
                    role: OpenAICompatibleAgentAdapter(
                        endpoint=config.endpoint,
                        credential=credential,
                        model=definition.model,
                        agent_id=definition.id,
                        agent_version=definition.version,
                        context_resolver=resolver,
                    )
                    for role, definition in self._agent_definitions.items()
                }
            )

    def run_task(
        self,
        task_id: TaskId,
        *,
        case_id: EvaluationCaseId | None = None,
    ) -> RuntimeRunResult:
        """Record a CaseStartedEvent and run the existing bounded serial orchestrator."""
        return self._run_task(task_id, case_id=case_id)

    def run_step(
        self, task_id: TaskId, control: BoundedRunControl
    ) -> RuntimeRunResult | RoleRunBoundary:
        """Execute at most one permitted delivery role with unchanged verdict gates."""
        try:
            return self._run_task(task_id, case_id=None, control=control)
        except RoleRunPending as pending:
            return pending.boundary

    @property
    def task_repository(self) -> TaskRepository:
        return self._repository

    def _run_task(
        self,
        task_id: TaskId,
        *,
        case_id: EvaluationCaseId | None,
        control: BoundedRunControl | None = None,
    ) -> RuntimeRunResult:
        task = self._repository.get(task_id)
        repository_root = Path(task.repository).expanduser().resolve(strict=False)
        if self._repository_root is not None and repository_root != self._repository_root:
            raise RuntimeConfigurationError(
                f"Task {task.id} repository does not match bound project root"
            )
        if not repository_root.is_dir():
            raise RuntimeConfigurationError(
                f"Task {task.id} repository is not an existing directory: {repository_root}"
            )
        if task.status in {TaskStatus.DONE, TaskStatus.BLOCKED, TaskStatus.FAILED}:
            raise TaskNotRunnable(f"Task {task.id} is terminal at {task.status.value}")
        selected_case = case_id or _default_case_id(task.id)
        # Linked recovery is part of the original failed demand, not a fresh success
        # to inflate the autonomous-delivery numerator. Its events remain observable.
        self._ensure_case_started(
            selected_case,
            task.id,
            task.base_ref,
            included=(
                "recovery_of_task_id" not in task.metadata
                and task.metadata.get("continuation_kind") != "pre_execution_restart"
            ),
        )
        if self._human_action_recorder is not None:
            self._human_action_recorder.record(task, selected_case, self._evaluation_store)
        context_builder = self._context_builder or FileRunContextBuilder(
            repository_root,
            sources=self._config.context_sources,
            context_store=self._context_store,
            budget=ContextBudget(
                max_input_tokens=self._config.context_max_input_tokens,
                reserved_output_tokens=4_000,
            ),
        )
        if self._coder_execution_inputs is not None:
            context_builder = BaselineRunContextBuilder(
                context_builder, self._context_store, self._coder_execution_inputs
            )
        instrumented = EvaluatingAgentAdapter(
            case_id=selected_case,
            delegate=self._agent_adapter,
            event_store=self._evaluation_store,
        )
        runner = RetryingOrchestrator(
            repository=self._repository,
            artifact_store=self._artifact_store,
            context_builder=context_builder,
            agent_adapter=instrumented,
            agent_definitions=self._agent_definitions,
            transition_gate=self._transition_gate,
            execution_control=control,
            interruption_control=self._interruption_control,
            delivery_failure_control=self._delivery_failure_control,
            invocation_control=self._invocation_control,
            coder_execution_inputs=self._coder_execution_inputs,
            verification_reservation=self._verification_reservation,
            coder_scope_floor=self._coder_scope_floor,
        )
        return RuntimeRunResult(case_id=selected_case, result=runner.run_task(task.id))

    def _ensure_case_started(
        self,
        case_id: EvaluationCaseId,
        task_id: TaskId,
        base_revision: str,
        *,
        included: bool = True,
    ) -> None:
        existing = self._evaluation_store.list_for_case(case_id)
        starts = tuple(event for event in existing if isinstance(event, CaseStartedEvent))
        if len(starts) > 1:
            raise RuntimeConfigurationError(f"case {case_id} has multiple CaseStartedEvent facts")
        if starts:
            start = starts[0]
            if (
                start.task_id != task_id
                or start.base_revision != base_revision
                or start.model_id != self._case_model_id
                or start.prompt_version != self._config.prompt_version
                or start.spec_version != self._config.spec_version
                or start.test_entrypoints != self._config.test_entrypoints
                or start.included != included
            ):
                raise RuntimeConfigurationError(
                    f"case {case_id} does not match its frozen Task/runtime identity"
                )
            return
        if existing:
            raise RuntimeConfigurationError(
                f"case {case_id} contains facts without CaseStartedEvent"
            )
        self._evaluation_store.append(
            CaseStartedEvent(
                event_id=_case_started_event_id(case_id),
                case_id=case_id,
                task_id=task_id,
                occurred_at=datetime.now(UTC),
                base_revision=base_revision,
                model_id=self._case_model_id,
                prompt_version=self._config.prompt_version,
                spec_version=self._config.spec_version,
                test_entrypoints=self._config.test_entrypoints,
                included=included,
            )
        )

    def close(self) -> None:
        """Close the durable TaskRepository while retaining committed facts."""
        self._repository.close()

    @property
    def evidence_store(self) -> FileEvidenceStore:
        """Expose the run evidence port to application services without widening Agent access."""
        return self._evidence_store

    def __enter__(self) -> "RuntimeSession":
        return self

    def __exit__(self, _exc_type: object, _exc: object, _traceback: object) -> None:
        self.close()


def _permissions(role: AgentRole, override: RoleAgentOverride | None) -> AgentPermissions:
    default_writes = {
        AgentRole.ORCHESTRATOR: (),
        AgentRole.CODER: ("src/**", "tests/**"),
        AgentRole.QA: ("tests/**",),
        AgentRole.REVIEWER: (),
    }[role]
    write_paths = (
        override.write_paths if override and override.write_paths is not None else default_writes
    )
    _validate_write_scope(role, write_paths)
    return AgentPermissions(
        read_paths=(
            override.read_paths
            if override and override.read_paths is not None
            else _DEFAULT_READ_PATHS
        ),
        write_paths=write_paths,
        commands=(
            override.commands if override and override.commands is not None else _DEFAULT_COMMANDS
        ),
        network=(
            override.network
            if override and override.network is not None
            else NetworkAccess.MODEL_ENDPOINT_ONLY
        ),
        can_change_state=role is AgentRole.ORCHESTRATOR,
    )


def _open_task_repository(
    config: RuntimeConfig,
    environment: Mapping[str, str],
) -> SqliteTaskRepository | MySqlTaskRepository:
    if config.persistence.backend == "sqlite":
        return SqliteTaskRepository(config.paths.database)
    dsn = environment.get(config.persistence.mysql_dsn_env)
    if not dsn:
        raise RuntimeConfigurationError(
            "required MySQL DSN environment variable is missing: "
            f"{config.persistence.mysql_dsn_env}"
        )
    return MySqlTaskRepository(dsn)


def _validate_write_scope(role: AgentRole, write_paths: tuple[NonEmptyStr, ...]) -> None:
    """Prevent a role override from widening v0.1's machine-enforced write boundary."""
    if role in {AgentRole.ORCHESTRATOR, AgentRole.REVIEWER} and write_paths:
        raise RuntimeConfigurationError(f"{role.value} cannot write repository paths in v0.1")
    allowed_prefixes = {
        AgentRole.CODER: ("src/", "tests/"),
        AgentRole.QA: ("tests/",),
    }.get(role, ())
    invalid = tuple(path for path in write_paths if not path.startswith(allowed_prefixes))
    if invalid:
        rendered = ", ".join(invalid)
        raise RuntimeConfigurationError(
            f"{role.value} write_paths exceed the v0.1 role boundary: {rendered}"
        )


def _default_case_id(task_id: str) -> EvaluationCaseId:
    digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:32]
    return f"case_{digest}"


def _case_started_event_id(case_id: str) -> str:
    digest = hashlib.sha256(f"case-started\0{case_id}".encode()).hexdigest()[:32]
    return f"evalevt_case_started_{digest}"


def _validated_repository_root(repository_root: str | Path | None) -> Path | None:
    if repository_root is None:
        return None
    resolved = Path(repository_root).expanduser().resolve(strict=False)
    if not resolved.is_dir():
        raise RuntimeConfigurationError(f"bound project root is not a directory: {resolved}")
    return resolved


def _validate_agent_definitions(
    definitions: Mapping[AgentRole, AgentDefinition],
) -> dict[AgentRole, AgentDefinition]:
    resolved = dict(definitions)
    missing = set(AgentRole) - set(resolved)
    extra = set(resolved) - set(AgentRole)
    mismatched = tuple(role for role, definition in resolved.items() if definition.role is not role)
    if missing or extra or mismatched:
        raise RuntimeConfigurationError("runtime AgentDefinitions must match every role exactly")
    ensure_unique((definition.id for definition in resolved.values()), "runtime agent IDs")
    return resolved


def _model_identity(definitions: Mapping[AgentRole, AgentDefinition]) -> str:
    routes = tuple(
        sorted(
            (
                role.value,
                definition.provider or "unknown",
                definition.model,
                definition.reasoning_effort or "unspecified",
            )
            for role, definition in definitions.items()
        )
    )
    models = {
        (provider, model, reasoning_effort) for _, provider, model, reasoning_effort in routes
    }
    if len(models) == 1:
        provider, model, reasoning_effort = next(iter(models))
        del provider
        return model if reasoning_effort == "unspecified" else f"{model}@{reasoning_effort}"
    encoded = json.dumps(routes, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return f"model-set-{hashlib.sha256(encoded).hexdigest()[:24]}"


__all__ = [
    "RoleAgentOverride",
    "RoleAwareAgentAdapter",
    "RuntimeConfig",
    "RuntimeConfigurationError",
    "RuntimePaths",
    "RuntimePersistence",
    "RuntimeRunResult",
    "RuntimeSession",
]
