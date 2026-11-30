"""Concrete Manager backend for the Team-owned production team."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeVar, cast, runtime_checkable

from ai_software_engineer.agents import (
    AgentRequest,
    CodexCliStructuredModelClient,
    FallbackStructuredModelClient,
    ResponsesStructuredModelClient,
    StoredContextResolver,
    StructuredModelClient,
    StructuredModelRoute,
)
from ai_software_engineer.agents.fallback import model_route_root
from ai_software_engineer.agents.route_override import model_route_override_root
from ai_software_engineer.artifacts import ArtifactStore, FileArtifactStore
from ai_software_engineer.config import (
    ModelProviderKind,
    ProductionConfig,
    ProductionConfigError,
    ProviderRouteConfig,
)
from ai_software_engineer.config.codex_proxy import codex_cli_proxy_key_environment
from ai_software_engineer.context import (
    ContextBudget,
    ContextBundle,
    ContextSource,
    FileContextStore,
)
from ai_software_engineer.context.native import (
    execution_native_rule_sources,
    native_rule_prompt_sources,
    rebind_native_rule_sources,
)
from ai_software_engineer.context.profile import repository_profile_context
from ai_software_engineer.design import (
    DesignerOutputRejected,
    DesignerService,
    DesignerServiceResult,
    FileDesignRecordStore,
    RunDesignerCommand,
)
from ai_software_engineer.domain import (
    AgentDefinition,
    AgentPermissions,
    AgentProfile,
    AgentRole,
    Artifact,
    ArtifactKind,
    ExecutionPlan,
    ImplementationReportArtifact,
    ModelPolicy,
    NetworkAccess,
    PlanArtifact,
    ProductApprovalDecision,
    ProductSpec,
    QaReportArtifact,
    QaReportStatus,
    ReviewReportArtifact,
    ReviewVerdict,
    RiskTier,
    Task,
    TaskConstraints,
    TaskStatus,
    TeamRole,
    TechnicalDesign,
    WorkItem,
    WorkItemStatus,
    derive_delivery_task,
)
from ai_software_engineer.domain.agent import DELIVERY_ROLE_INPUTS
from ai_software_engineer.domain.delivery_resolution import RejectedKnowledgePreparationEvidence
from ai_software_engineer.domain.engineering_authority import (
    EngineeringPolicy,
    EngineeringScope,
    LocalOperatorPrincipal,
    OperatorDuty,
)
from ai_software_engineer.domain.execution_baseline import BaselinePurpose
from ai_software_engineer.domain.model import ProviderRouteKind
from ai_software_engineer.git.policy import delivery_write_paths
from ai_software_engineer.knowledge.models import digest
from ai_software_engineer.manager.baseline import (
    FileProjectBaselineCompilationStore,
    ProjectSpecBaseline,
)
from ai_software_engineer.manager.coder_scope_grants import (
    task_coder_scope_floor,
    task_coder_scope_paths,
)
from ai_software_engineer.manager.delivery import (
    ApproveProductSpec,
    DeliveryBackendFailure,
    DeliveryBackendPending,
    DeliveryFailureSnapshot,
    ReplyToProduct,
    StartProjectDelivery,
)
from ai_software_engineer.manager.delivery_checkpoint import (
    DeliveryFailureCode,
    DeliveryStage,
    FileProjectDeliveryCheckpointStore,
    ProjectDeliveryCheckpoint,
    checkpoint_sha256_is_ancestor,
)
from ai_software_engineer.manager.delivery_preflight import DeliveryPreflightReceipt
from ai_software_engineer.manager.dispatch import (
    CommitDispatchRequest,
    ContinuationDispatchRecord,
    DeliveryAllocation,
    DispatchCommitRecord,
    DispatchError,
    DispatchRejected,
    DispatchStoreUnavailable,
    DispatchWorkforceSnapshot,
    ManagerDispatchService,
    RecoveryDispatchRecord,
)
from ai_software_engineer.manager.execution_baseline import ExecutionBaselineService
from ai_software_engineer.manager.legacy_audit import EngineeringHumanActionRecorder
from ai_software_engineer.manager.mysql_dispatch_authority import (
    MySqlDispatchAuthority,
)
from ai_software_engineer.manager.native_verification import (
    NativeRoleVerificationInputsReader,
    RegisteredNativePythonVerifier,
)
from ai_software_engineer.manager.preparation import (
    ManagerSkillService,
    PrepareProjectRequest,
    PrepareProjectResult,
    PrepareProjectStatus,
    ProjectPreparationDrift,
    ProjectRuleProvider,
)
from ai_software_engineer.manager.production_agents import (
    StructuredDesignerAgentAdapter,
    StructuredPlannerAgentAdapter,
    StructuredProductAgentAdapter,
)
from ai_software_engineer.manager.production_delivery import (
    ConfiguredDeliveryRouteAdapterFactory,
    DeliveryRouteAdapterFactory,
    DispatchDeliveryAgentAdapter,
)
from ai_software_engineer.manager.rejected_candidate_reentry import RejectedCandidateReentryProof
from ai_software_engineer.manager.stages import (
    ProjectStage,
    ProjectStageAdvancer,
    StageAdvanceAuthorization,
    StageAdvanceRequest,
)
from ai_software_engineer.manager.stopped_execution_checkpoint import (
    StoppedCoderExecutionProof,
    read_stopped_coder_execution,
)
from ai_software_engineer.manager.store import FileProjectPreparationStore
from ai_software_engineer.manager.team_roster import (
    DELIVERY_CAPABILITIES,
    production_team_roster,
)
from ai_software_engineer.orchestration import (
    BlockedResult,
    DispatchTaskMaterializer,
    ExecutionPlanAgentAdapter,
    RetryClassification,
    RetryDeliveryResult,
    RetryResult,
)
from ai_software_engineer.orchestration.execution_baseline import CoderExecutionInputResolver
from ai_software_engineer.planning import (
    FileExecutionPlanStore,
    PlannerContextBuilder,
    PlannerRunOutcome,
    PlannerStageService,
    PlanningPreviewService,
    PlanningStageResult,
    ProduceExecutionPlanCommand,
)
from ai_software_engineer.product import (
    FileProductRecordStore,
    HumanProductDecisionCommand,
    HumanProductDecisionVerifier,
    ProductDiscoveryResult,
    ProductDiscoveryService,
    RecordHumanMessageCommand,
    RunProductAgentCommand,
    StartProductDiscoveryCommand,
    VerifiedHumanProductDecision,
)
from ai_software_engineer.repository_profile import BuildSystem, RepositoryProfile
from ai_software_engineer.repository_workspace import (
    RepositoryWorkspace,
    RepositoryWorkspaceRegistry,
)
from ai_software_engineer.runtime import (
    RuntimeConfig,
    RuntimePaths,
    RuntimePersistence,
    RuntimeSession,
)
from ai_software_engineer.runtime_workspace import (
    FileTeamWorkforceStore,
    TeamWorkforceWorkspace,
    load_repository_profile,
)
from ai_software_engineer.scheduling import ModelRouter, PortfolioScheduler
from ai_software_engineer.spec_compiler import SpecRule
from ai_software_engineer.store import MySqlTaskRepository, TaskRepository
from ai_software_engineer.swift_verification import SWIFT_VERIFICATION_COMMANDS
from ai_software_engineer.work_queue.execution_store import MySqlRoleQueue, QueuedRoleStep
from ai_software_engineer.work_queue.invocation import (
    DeliveryInvocationStart,
    DurableInvocationControl,
)
from ai_software_engineer.work_queue.ports import DeliveryQueuePending

if TYPE_CHECKING:
    from ai_software_engineer.recovery.models import RecoveryPlan
    from ai_software_engineer.team_workspace import TeamWorkspace

Clock = Callable[[], datetime]
ResultT = TypeVar("ResultT")
PRODUCTION_DELIVERY_CONTEXT_BUDGET = ContextBudget(
    # Candidate verification must carry the complete base-to-candidate diff
    # after the role Context and sealed artifacts have been serialized.  Keep
    # this as one explicit production contract; BoundCandidateSource still
    # refuses truncation and checks the final prompt against this limit.
    max_input_tokens=256_000,
    reserved_output_tokens=4_000,
)
PRODUCTION_DELIVERY_MAX_ATTEMPTS = 3
_ALL_CAPABILITIES = DELIVERY_CAPABILITIES
_ROLE_INPUTS = DELIVERY_ROLE_INPUTS
_ROLE_OUTPUTS = {
    AgentRole.ORCHESTRATOR: (ArtifactKind.PLAN,),
    AgentRole.CODER: (ArtifactKind.CODER_PROGRESS, ArtifactKind.IMPLEMENTATION_REPORT),
    AgentRole.QA: (ArtifactKind.QA_REPORT,),
    AgentRole.REVIEWER: (ArtifactKind.REVIEW_REPORT,),
}


class StructuredClientFactory(Protocol):
    def for_project(
        self,
        repository_root: Path,
        role: TeamRole = TeamRole.PRODUCT,
    ) -> StructuredModelClient: ...


@runtime_checkable
class MultiRepositoryStructuredClientFactory(Protocol):
    """Optional structured-client seam for one Requirement spanning repositories."""

    def for_projects(
        self,
        repository_roots: tuple[Path, ...],
        role: TeamRole = TeamRole.PRODUCT,
    ) -> StructuredModelClient: ...


def _with_route_overrides[C](clients: C, root: Path) -> C:
    """Bind Task-scoped human model decisions when the factory supports them."""
    bind = getattr(clients, "with_route_overrides", None)
    return cast(C, bind(root)) if callable(bind) else clients


class ConfiguredStructuredClientFactory:
    """Build the configured upstream route chain without persisting credentials."""

    def __init__(
        self,
        config: ProductionConfig,
        environment: Mapping[str, str],
        *,
        route_override_root: Path | None = None,
    ) -> None:
        self._config = config
        self._environment = dict(environment)
        self._route_override_root = route_override_root

    def with_route_overrides(self, root: Path) -> ConfiguredStructuredClientFactory:
        return ConfiguredStructuredClientFactory(
            self._config, self._environment, route_override_root=root
        )

    def for_project(
        self,
        repository_root: Path,
        role: TeamRole = TeamRole.PRODUCT,
    ) -> StructuredModelClient:
        return self.for_projects((repository_root,), role)

    def for_task(
        self,
        repository_root: Path,
        role: TeamRole,
        task_id: str,
    ) -> StructuredModelClient:
        """Honor a human-approved model choice recorded for this Task and role."""
        from ai_software_engineer.agents.route_override import (
            FileModelRouteOverrideStore,
            ModelRouteOverrideError,
            apply_route_override,
        )

        if self._route_override_root is None or role.value not in {
            agent_role.value for agent_role in AgentRole
        }:
            return self.for_projects((repository_root,), role)
        configured = self._config.routes_for(role)
        override = FileModelRouteOverrideStore(self._route_override_root).current(
            task_id, AgentRole(role.value)
        )
        try:
            ordered = apply_route_override(configured, override)
        except ModelRouteOverrideError as error:
            raise ProductionConfigError(str(error)) from error
        return self.for_projects((repository_root,), role, routes=ordered)

    def for_projects(
        self,
        repository_roots: tuple[Path, ...],
        role: TeamRole = TeamRole.PRODUCT,
        *,
        routes: tuple[ProviderRouteConfig, ...] | None = None,
    ) -> StructuredModelClient:
        if not repository_roots:
            raise ValueError("structured model execution requires a project root")
        if not self._config.live_model_execution:
            raise ProductionConfigError(
                "live_model_execution is disabled in the production configuration"
            )
        chain: list[StructuredModelRoute] = []
        for route in routes if routes is not None else self._config.routes_for(role):
            if route.kind is ModelProviderKind.CODEX_CLI:
                proxy = self._config.effective_connection_mode(route) == "proxy"
                if proxy:
                    try:
                        codex_cli_proxy_key_environment(
                            self._environment, self._config.codex_cli_proxy_api_key_env
                        )
                    except ValueError as error:
                        raise ProductionConfigError(
                            "Codex CLI proxy API key environment variable is missing: "
                            f"{self._config.codex_cli_proxy_api_key_env}"
                        ) from error
                client: StructuredModelClient = CodexCliStructuredModelClient(
                    repository_root=repository_roots[0],
                    additional_repository_roots=repository_roots[1:],
                    model=route.model,
                    executable=self._config.codex_executable,
                    proxy_base_url=self._config.codex_cli_proxy_base_url if proxy else None,
                    proxy_api_key_env=self._config.codex_cli_proxy_api_key_env if proxy else None,
                    reasoning_effort=route.reasoning_effort,
                    environment=self._environment,
                    allow_native_commands=role is not TeamRole.MANAGER,
                )
            elif route.kind is ModelProviderKind.CLAUDE_CLI:
                from ai_software_engineer.agents.claude_cli import ClaudeCliStructuredModelClient

                client = ClaudeCliStructuredModelClient(
                    repository_root=repository_roots[0],
                    additional_repository_roots=repository_roots[1:],
                    model=route.model,
                    executable=self._config.claude_executable,
                    reasoning_effort=route.reasoning_effort,
                    environment=self._environment,
                    allow_repository_reads=role is not TeamRole.MANAGER,
                )
            else:
                assert route.api_key_env is not None and route.endpoint is not None
                credential = self._environment.get(route.api_key_env)
                if not credential:
                    raise ProductionConfigError(
                        "enabled Responses route is missing API key environment variable: "
                        f"{route.api_key_env}"
                    )
                client = ResponsesStructuredModelClient(
                    endpoint=route.endpoint,
                    credential=credential,
                    model=route.model,
                    reasoning_effort=route.reasoning_effort,
                )
            chain.append(
                StructuredModelRoute(
                    provider=route.provider,
                    model=route.model,
                    client=client,
                    reasoning_effort=route.reasoning_effort,
                    supports_images=route.accepts_image_input(),
                    route_kind=route.kind.value,
                    connection_mode=self._config.effective_connection_mode(route),
                )
            )
        return FallbackStructuredModelClient(tuple(chain), role=role)


_DISPATCH_RETRIES = 3


def _mysql_code_suffix(error: BaseException) -> str:
    # Only the numeric MySQL error code is safe to surface, never server text.
    cause = error.__cause__
    code = cause.args[0] if cause is not None and cause.args else None
    return f" (MySQL {code})" if isinstance(code, int) else ""


class _NoProjectRules(ProjectRuleProvider):
    def rules_for(self, profile: RepositoryProfile) -> Sequence[SpecRule]:
        del profile
        return ()


class _CliHumanDecisionVerifier:
    """Treat the explicit ``ase project approve`` command as the trusted boundary."""

    def verify(self, command: HumanProductDecisionCommand) -> VerifiedHumanProductDecision:
        return VerifiedHumanProductDecision(
            approval_reference=command.approval_reference,
            request_id=command.request_id,
            product_spec_id=command.product_spec_id,
            product_spec_sha256=command.product_spec_sha256,
            decision=ProductApprovalDecision.APPROVED,
            operator_id="cli-user",
            rationale=command.approval_reference,
            decided_at=command.submitted_at,
        )


@dataclass(frozen=True, slots=True)
class _ProjectFacts:
    preparation: PrepareProjectResult
    workspace: RepositoryWorkspace
    profile: RepositoryProfile
    baseline: ProjectSpecBaseline
    product: FileProductRecordStore
    design: FileDesignRecordStore
    planning: FileExecutionPlanStore


class _PreparationCheckpointDrift(ValueError):
    """A durable Delivery points at preparation facts that are no longer current."""

    def __init__(self, expected: str, current: str | None) -> None:
        self.expected = expected
        self.current = current
        current_text = current or "未知"
        super().__init__(
            "交付绑定的代码基线已漂移：历史准备摘要 "  # noqa: RUF001
            f"{expected}，当前准备摘要 {current_text}。平台不会自动 rebase 或覆盖历史事实；"  # noqa: RUF001
            "请基于当前代码基线重新准备，并生成精确的恢复或候选验证计划。"  # noqa: RUF001
        )


@dataclass(frozen=True, slots=True)
class _FrozenPreparationStageAdvancer:
    """Advance an already sealed Requirement without re-reading a mutable checkout."""

    preparation: PrepareProjectResult
    clock: Clock

    def advance_stage(self, request: StageAdvanceRequest) -> StageAdvanceAuthorization:
        if request.preparation != self.preparation.preparation:
            raise ValueError("stage advancement uses another Requirement preparation")
        return ProjectStageAdvancer().advance_stage(request, authorized_at=self.clock())


class ProductionProjectDeliveryBackend:
    """Compose native stage services behind the unified Manager facade."""

    def __init__(
        self,
        *,
        config: ProductionConfig,
        environment: Mapping[str, str],
        organization: TeamWorkforceWorkspace,
        registry: RepositoryWorkspaceRegistry,
        platform_rules: Sequence[SpecRule],
        project_rule_provider: ProjectRuleProvider | None = None,
        structured_clients: StructuredClientFactory | None = None,
        delivery_route_adapters: DeliveryRouteAdapterFactory | None = None,
        clock: Clock | None = None,
        preparation_guard: Callable[[], None] | None = None,
        delivery_context_sources: tuple[ContextSource, ...] = (),
        human_decision_verifier: HumanProductDecisionVerifier | None = None,
        frozen_preparation: PrepareProjectResult | None = None,
        frozen_source_revision: str | None = None,
        trusted_plan_projection: bool = False,
        trusted_legacy_product_projection: bool = False,
        role_queue: MySqlRoleQueue | None = None,
        operator_principal: LocalOperatorPrincipal | None = None,
    ) -> None:
        if (frozen_preparation is None) != (frozen_source_revision is None):
            raise ValueError("frozen preparation and source revision must be supplied together")
        if frozen_preparation is not None:
            if (
                frozen_preparation.status is not PrepareProjectStatus.PREPARED
                or frozen_preparation.preparation is None
            ):
                raise ValueError("frozen delivery requires a prepared project checkpoint")
            if not _is_durable_git_revision(cast(str, frozen_source_revision)):
                raise ValueError("frozen delivery requires a durable Git source revision")
        self._role_queue = role_queue
        self._operator_principal = operator_principal or LocalOperatorPrincipal.trusted_local()
        self._config = config
        self._environment = dict(environment)
        self._organization = organization
        self._registry = registry
        self._clock = clock or (lambda: datetime.now(UTC))
        self._preparation_guard = preparation_guard
        self._delivery_context_sources = delivery_context_sources
        self._human_decision_verifier = human_decision_verifier or _CliHumanDecisionVerifier()
        self._frozen_preparation = frozen_preparation
        self._frozen_source_revision = frozen_source_revision
        self._trusted_plan_projection = trusted_plan_projection
        self._trusted_legacy_product_projection = trusted_legacy_product_projection
        self._baseline_store = FileProjectBaselineCompilationStore()
        self._preparer = ManagerSkillService(
            organization=organization,
            registry=registry,
            platform_rules=platform_rules,
            rule_provider=project_rule_provider or _NoProjectRules(),
            preparation_store_factory=FileProjectPreparationStore,
            baseline_recorder=self._baseline_store,
            clock=self._clock,
            versioned_preparations=True,
        )
        self._stage_advancer = (
            self._preparer
            if frozen_preparation is None
            else _FrozenPreparationStageAdvancer(frozen_preparation, self._clock)
        )
        self._structured_clients = structured_clients or ConfiguredStructuredClientFactory(
            config, self._environment
        )
        self._delivery_route_adapters = delivery_route_adapters
        self._dsn = config.require_mysql_dsn(self._environment)

    def prepare(self, repository_root: str) -> PrepareProjectResult:
        if self._frozen_preparation is not None:
            prepared = self._frozen_preparation.preparation
            assert prepared is not None
            if Path(repository_root).resolve() != Path(prepared.repository_root).resolve():
                raise ValueError("frozen preparation belongs to another repository")
            return self._frozen_preparation
        if self._preparation_guard is not None:
            self._preparation_guard()
        return self._preparer.prepare_project(
            PrepareProjectRequest(repository_root=repository_root)
        )

    def prepared_context(self, preparation: PrepareProjectResult) -> tuple[ContextSource, ...]:
        """Export verified, readable preparation facts for a joint Product conversation."""
        facts = self._facts(preparation)
        return (
            repository_profile_context(facts.profile),
            ContextSource(
                source_id="project.baseline",
                uri=f"baseline://{facts.profile.repository_id}",
                content=json.dumps(facts.baseline.to_wire(), sort_keys=True),
                required=True,
            ),
        )

    def delivery_base_revision(self, repository_root: Path) -> str:
        """Resolve Task base from a frozen Requirement or a standalone clean checkout."""

        if self._frozen_source_revision is None:
            return _clean_git_head(repository_root)
        prepared = self._frozen_preparation
        assert prepared is not None and prepared.preparation is not None
        if repository_root.resolve() != Path(prepared.preparation.repository_root).resolve():
            raise ValueError("frozen source revision belongs to another repository")
        _require_git_revision(repository_root, self._frozen_source_revision)
        return self._frozen_source_revision

    def task_source_revision(self, task_id: str, *, repository_root: str) -> str:
        """Read a successor Task's durable Git base for historical recovery.

        A legacy preparation can contain a RepositoryProfile whose revision is
        ``unknown`` when it was created from a Git worktree.  Recovery may use
        the Task's frozen ``base_ref`` as the source revision, but only after
        checking the exact Task repository and the durable revision shape.  It
        must never infer this value from the mutable checkout.
        """

        repository = MySqlTaskRepository(self._dsn)
        try:
            task = repository.get(task_id)
        finally:
            repository.close()
        if Path(task.repository).resolve() != Path(repository_root).resolve():
            raise ValueError("native child Task belongs to another repository")
        if not _is_durable_git_revision(task.base_ref):
            raise ValueError("native child Task has no durable Git source revision")
        return task.base_ref

    def authorize_product_action(self) -> None:
        """Trusted Host/Backend boundary; neither request nor model can supply duties."""
        self._operator_principal.require_duty(OperatorDuty.PRODUCT)

    def start_product(
        self,
        delivery_id: str,
        preparation: PrepareProjectResult,
        command: StartProjectDelivery,
    ) -> ProductDiscoveryResult:
        self.authorize_product_action()

        def execute() -> ProductDiscoveryResult:
            facts = self._facts(preparation)
            service = self._product_service(facts)
            suffix = _suffix(delivery_id)
            started = service.start(
                StartProductDiscoveryCommand(
                    operation_id=f"start_{suffix}",
                    request_id=f"request_{suffix}",
                    title=command.title,
                    initial_requirement=command.requirement,
                    submitted_at=command.submitted_at,
                )
            )
            return service.run_product(
                RunProductAgentCommand(
                    run_id=f"run_product_{suffix}",
                    request_id=started.checkpoint.request_id,
                    expected_checkpoint_sha256=started.checkpoint.checkpoint_sha256,
                    submitted_at=command.submitted_at,
                )
            )

        return self._guard("Product", execute)

    def reply_product(
        self,
        checkpoint: ProjectDeliveryCheckpoint,
        command: ReplyToProduct,
    ) -> ProductDiscoveryResult:
        self.authorize_product_action()

        def execute() -> ProductDiscoveryResult:
            facts = self._facts_for_checkpoint(checkpoint)
            service = self._product_service(facts)
            assert checkpoint.request_id is not None
            sequence = checkpoint.sequence
            recorded = service.record_human_message(
                RecordHumanMessageCommand(
                    operation_id=f"reply_{_suffix(checkpoint.delivery_id)}_{sequence}",
                    request_id=checkpoint.request_id,
                    expected_checkpoint_sha256=cast(str, checkpoint.product_checkpoint_sha256),
                    content=command.message,
                    submitted_at=command.submitted_at,
                )
            )
            return service.run_product(
                RunProductAgentCommand(
                    run_id=f"run_product_reply_{_suffix(checkpoint.delivery_id)}_{sequence}",
                    request_id=checkpoint.request_id,
                    expected_checkpoint_sha256=recorded.checkpoint.checkpoint_sha256,
                    submitted_at=command.submitted_at,
                )
            )

        return self._guard("Product reply", execute)

    def approve_product(
        self,
        checkpoint: ProjectDeliveryCheckpoint,
        command: ApproveProductSpec,
    ) -> ProductDiscoveryResult:
        self.authorize_product_action()

        def execute() -> ProductDiscoveryResult:
            facts = self._facts_for_checkpoint(checkpoint)
            assert checkpoint.request_id is not None
            assert checkpoint.product_spec_id is not None
            assert checkpoint.product_spec_sha256 is not None
            return self._product_service(facts).decide_as_human(
                HumanProductDecisionCommand(
                    operation_id=_approval_operation_id(checkpoint.delivery_id),
                    request_id=checkpoint.request_id,
                    expected_checkpoint_sha256=cast(str, checkpoint.product_checkpoint_sha256),
                    product_spec_id=checkpoint.product_spec_id,
                    product_spec_sha256=checkpoint.product_spec_sha256,
                    approval_reference=command.approval_reference,
                    submitted_at=command.submitted_at,
                )
            )

        return self._guard("Product approval", execute)

    def run_designer(
        self,
        checkpoint: ProjectDeliveryCheckpoint,
    ) -> DesignerServiceResult:
        def execute() -> DesignerServiceResult:
            facts = self._facts_for_checkpoint(checkpoint)
            request_id = cast(str, checkpoint.request_id)
            revision = facts.product.current_request_revision(request_id)
            spec = facts.product.find_product_spec(cast(str, checkpoint.product_spec_id))
            approval = facts.product.find_approval(cast(str, checkpoint.approval_id))
            if spec is None or approval is None:
                raise ValueError("approved Product facts are missing")
            authorization = self._product_authorization(facts, checkpoint.delivery_id)
            service = DesignerService(
                design_store=facts.design,
                product_store=facts.product,
                adapter=StructuredDesignerAgentAdapter(
                    self._structured_clients.for_project(
                        facts.workspace.repository_root,
                        TeamRole.DESIGNER,
                    )
                ),
                stage_advancer=self._stage_advancer,
            )
            preparation = facts.preparation.preparation
            assert preparation is not None
            return service.run(
                RunDesignerCommand(
                    run_id=_designer_run_id(checkpoint.delivery_id),
                    preparation=preparation,
                    repository_profile=facts.profile,
                    project_baseline=facts.baseline,
                    request_revision=revision,
                    product_spec=spec,
                    product_approval=approval,
                    solution_design_authorization=authorization,
                    submitted_at=checkpoint.checkpointed_at,
                )
            )

        return self._guard("Designer", execute)

    def run_planner(self, checkpoint: ProjectDeliveryCheckpoint) -> PlanningStageResult:
        def execute() -> PlanningStageResult:
            facts = self._facts_for_checkpoint(checkpoint)
            design_run = facts.design.get_run(_designer_run_id(checkpoint.delivery_id))
            design_checkpoint = facts.design.get_checkpoint(
                _designer_run_id(checkpoint.delivery_id)
            )
            design = design_run.technical_design
            revision = design_run.next_request_revision
            authorization = design_run.planning_authorization
            spec = facts.product.find_product_spec(cast(str, checkpoint.product_spec_id))
            approval = facts.product.find_approval(cast(str, checkpoint.approval_id))
            if design is None or revision is None or authorization is None:
                raise ValueError("Planner design handoff is incomplete")
            if spec is None or approval is None:
                raise ValueError("Planner Product handoff is incomplete")
            base_run_id = _planner_run_id(checkpoint.delivery_id)
            prior_run = facts.planning.find_run(base_run_id)
            planner_run_id = base_run_id
            transitioned_at = checkpoint.checkpointed_at
            if prior_run is not None:
                if prior_run.outcome in {
                    PlannerRunOutcome.FAILED,
                    PlannerRunOutcome.TIMED_OUT,
                }:
                    # A failed immutable receipt cannot be replayed with the new
                    # checkpoint timestamp.  Give this bounded retry its own run
                    # identity while retaining the old failure as evidence.
                    planner_run_id = _planner_retry_run_id(
                        checkpoint.delivery_id, checkpoint.sequence
                    )
                elif prior_run.outcome is PlannerRunOutcome.READY_FOR_DELIVERY:
                    # Crash recovery of a successful run must replay its exact input.
                    transitioned_at = prior_run.recorded_at
            service = PlannerStageService(
                context_builder=PlannerContextBuilder(),
                adapter=StructuredPlannerAgentAdapter(
                    self._structured_clients.for_project(
                        facts.workspace.repository_root,
                        TeamRole.PLANNER,
                    )
                ),
                execution_plans=facts.planning,
                planning_decisions=None if self._trusted_plan_projection else facts.planning,
                request_revisions=facts.product,
                design_records=facts.design,
            )
            from ai_software_engineer.multi_directory.production import DerivedStageInputs

            projected_window = (
                self._structured_clients.plan.execution_window
                if isinstance(self._structured_clients, DerivedStageInputs)
                else None
            )
            return service.produce(
                ProduceExecutionPlanCommand(
                    run_id=planner_run_id,
                    current_request_revision=revision,
                    product_spec=spec,
                    product_approval=approval,
                    technical_design=design,
                    design_checkpoint=design_checkpoint,
                    planning_authorization=authorization,
                    expected_execution_plan_version=1,
                    transitioned_at=transitioned_at,
                    execution_window=(
                        prior_run.execution_plan.execution_window
                        if prior_run is not None
                        and prior_run.outcome is PlannerRunOutcome.READY_FOR_DELIVERY
                        and prior_run.execution_plan is not None
                        else projected_window
                        or self._config.execution_retry_policy.coder_execution_window(
                            _delivery_timeout_seconds(AgentRole.CODER)
                        )
                    ),
                )
            )

        return self._guard("Planner", execute)

    def commit_dispatch(self, checkpoint: ProjectDeliveryCheckpoint) -> DispatchCommitRecord:
        return self._guard("Dispatch", lambda: self._commit_dispatch_retrying(checkpoint))

    def _commit_dispatch_retrying(
        self, checkpoint: ProjectDeliveryCheckpoint
    ) -> DispatchCommitRecord:
        """A dispatch transaction that failed in MySQL was rolled back; retry it.

        Parallel Requirements contend for the one dispatch authority row, and a
        single unavailable moment used to stop the Requirement for a human.
        """
        from ai_software_engineer.orchestration.retry import transient_backoff

        for failures in range(1, _DISPATCH_RETRIES + 1):
            try:
                return self._commit_dispatch(checkpoint)
            except DispatchStoreUnavailable:
                transient_backoff(failures)
        return self._commit_dispatch(checkpoint)

    def run_delivery(self, checkpoint: ProjectDeliveryCheckpoint) -> RetryResult:
        try:
            return self._guard("Delivery", lambda: self._run_delivery(checkpoint))
        except DeliveryQueuePending as pending:
            if checkpoint.task_id is None:
                raise
            raise DeliveryBackendPending(self._delivery_snapshot(checkpoint.task_id)) from pending
        except DeliveryBackendFailure as error:
            if checkpoint.task_id is None:
                raise
            snapshot = self._delivery_snapshot(checkpoint.task_id)
            raise DeliveryBackendFailure(
                error.code,
                error.safe_summary,
                snapshot=snapshot,
            ) from error

    def _delivery_snapshot(self, task_id: str) -> DeliveryFailureSnapshot:
        repository = MySqlTaskRepository(self._dsn)
        try:
            task = repository.get(task_id)
            events = repository.list_events(task.id)
            revision = repository.current_revision(task.id)
            if (
                revision != len(events)
                or repository.get(task.id) != task
                or repository.current_revision(task.id) != revision
                or (events and events[-1].to_status is not task.status)
            ):
                raise ValueError("delivery checkpoint snapshot event revision mismatch")
            candidate = next(
                (
                    event.source_revision
                    for event in reversed(events)
                    if event.reason in {"candidate_ready", "candidate_recovered"}
                ),
                None,
            )
            return DeliveryFailureSnapshot(
                task=task,
                task_revision=revision,
                candidate_revision=candidate,
            )
        finally:
            repository.close()

    def reconcile(self, checkpoint: ProjectDeliveryCheckpoint) -> None:
        def execute() -> None:
            facts = self._facts_for_checkpoint(checkpoint)
            if checkpoint.product_checkpoint_sha256 is not None:
                current = facts.product.current_checkpoint(cast(str, checkpoint.request_id))
                if current.checkpoint_sha256 != checkpoint.product_checkpoint_sha256:
                    raise ValueError("Product checkpoint drifted")
            if checkpoint.technical_design_id is not None:
                run = facts.design.get_run(_designer_run_id(checkpoint.delivery_id))
                if (
                    run.technical_design is None
                    or run.technical_design.technical_design_sha256
                    != checkpoint.technical_design_sha256
                ):
                    raise ValueError("Designer checkpoint drifted")
            if checkpoint.execution_plan_id is not None:
                plan = facts.planning.get_execution_plan(checkpoint.execution_plan_id)
                if plan.execution_plan_sha256 != checkpoint.execution_plan_sha256:
                    raise ValueError("Planner checkpoint drifted")
            if checkpoint.dispatch_commit_id is not None:
                authority = MySqlDispatchAuthority(
                    self._dsn,
                    request_revisions=facts.product,
                    planner_records=facts.planning,
                )
                commit = authority.get_allocation(checkpoint.dispatch_commit_id)
                if commit.dispatch_sha256 != checkpoint.dispatch_commit_sha256:
                    raise ValueError("Dispatch checkpoint drifted")
            if checkpoint.verification_plan_sha256 is not None:
                from ai_software_engineer.recovery.models import RecoveryScope
                from ai_software_engineer.recovery.store import FileRecoveryStore

                scope = RecoveryScope(
                    team_id=self._config.team_id,
                    repository_id=checkpoint.repository_id,
                    repository_root=checkpoint.repository_root,
                    delivery_id=checkpoint.delivery_id,
                )
                store = FileRecoveryStore(
                    facts.workspace.root
                    / "state"
                    / f"candidate-verification-{checkpoint.delivery_id}",
                    scope=scope,
                )
                verification_plan = store.get_verification_plan(checkpoint.verification_plan_sha256)
                completion = store.get_verification_completion(verification_plan.plan_sha256)
                journal = FileProjectDeliveryCheckpointStore(
                    facts.workspace.root / "state/project-deliveries",
                    read_only=True,
                )
                history = journal.list(checkpoint.delivery_id)
                if len(history) < 2 or history[-1] != checkpoint:
                    raise ValueError("accepted candidate verification history drifted")
                source = history[-2]
                if (
                    not completion.verified
                    or completion.completion_sha256 != checkpoint.verification_completion_sha256
                    or not checkpoint_sha256_is_ancestor(
                        history[:-1], verification_plan.native_checkpoint_sha256
                    )
                    or checkpoint.previous_checkpoint_sha256 != source.checkpoint_sha256
                    or verification_plan.inputs.task_id != checkpoint.task_id
                    or verification_plan.inputs.candidate_revision != checkpoint.candidate_revision
                ):
                    raise ValueError("accepted candidate verification drifted")

        self._guard("Reconciliation", execute)

    def accepted_delivery_evidence(self, checkpoint: ProjectDeliveryCheckpoint) -> tuple[str, ...]:
        """Return durable native QA/Review references without invoking an Agent."""

        self.reconcile(checkpoint)
        if (
            checkpoint.stage is not DeliveryStage.DONE
            or checkpoint.candidate_revision is None
            or checkpoint.task_id is None
        ):
            raise ValueError("single-repository acceptance requires a completed native delivery")
        if checkpoint.verification_completion_sha256 is not None:
            if checkpoint.verification_plan_sha256 is None:
                raise ValueError("candidate verification completion has no plan")
            return (
                checkpoint.verification_plan_sha256,
                checkpoint.verification_completion_sha256,
            )
        facts = self._facts_for_checkpoint(checkpoint)
        paths = _runtime_paths(facts.workspace)
        repository = MySqlTaskRepository(self._dsn)
        try:
            result = _terminal_delivery_result(
                repository,
                FileArtifactStore(paths.artifacts),
                checkpoint.task_id,
            )
        finally:
            repository.close()
        if not isinstance(result, RetryDeliveryResult):
            raise ValueError("native delivery has no accepted QA/Review artifact chain")
        if result.candidate_revision != checkpoint.candidate_revision:
            raise ValueError("native accepted candidate drifted")
        return result.artifact_ids

    def _commit_dispatch(self, checkpoint: ProjectDeliveryCheckpoint) -> DispatchCommitRecord:
        facts = self._facts_for_checkpoint(checkpoint)
        preparation = facts.preparation.preparation
        assert preparation is not None
        if checkpoint.execution_plan_id is None:
            raise ValueError("dispatch checkpoint has no ExecutionPlan reference")
        plan = facts.planning.get_execution_plan(checkpoint.execution_plan_id)
        if checkpoint.execution_plan_sha256 != plan.execution_plan_sha256:
            raise ValueError("dispatch checkpoint ExecutionPlan digest drifted")
        planner_run = facts.planning.find_run_for_execution_plan(plan.id)
        if planner_run is None:
            raise ValueError("dispatch has no durable Planner run for the ExecutionPlan")
        planner_checkpoint = facts.planning.get_checkpoint(planner_run.run_id)
        planner_plan = planner_run.execution_plan
        ready_revision = planner_run.ready_request_revision
        design_run = facts.design.get_run(_designer_run_id(checkpoint.delivery_id))
        design = design_run.technical_design
        spec = facts.product.find_product_spec(cast(str, checkpoint.product_spec_id))
        approval = facts.product.find_approval(cast(str, checkpoint.approval_id))
        if planner_plan is None or ready_revision is None or design is None:
            raise ValueError("Dispatch design/planning handoff is incomplete")
        if planner_plan != plan:
            raise ValueError("Planner receipt does not match the checkpoint ExecutionPlan")
        if spec is None or approval is None:
            raise ValueError("Dispatch Product handoff is incomplete")
        task_id = f"task_{_suffix(checkpoint.delivery_id)}"
        base_ref = self.delivery_base_revision(facts.workspace.repository_root)
        retry_policy = self._config.execution_retry_policy.delivery_policy()
        from ai_software_engineer.domain.continuation import InterruptionContinuationPolicy

        interruption_policy = InterruptionContinuationPolicy.for_retry_budget(
            max_work_attempts=retry_policy.max_work_attempts,
            max_coder_transient_failures=retry_policy.transient_limit(AgentRole.CODER),
        )
        engineering_policy = (
            EngineeringPolicy.bounded_local(
                scope=EngineeringScope(
                    team_id=self._config.team_id,
                    project_id=facts.workspace.manifest.project_id,
                    repository_id=facts.workspace.repository_id,
                    repository_root=str(facts.workspace.repository_root),
                ),
                principal=self._operator_principal,
            )
            if OperatorDuty.ENGINEERING in self._operator_principal.duties
            else None
        )
        constraints = _task_constraints(
            facts.profile, design, max_attempts=retry_policy.execution_limit
        )
        task = derive_delivery_task(
            preparation,
            ready_revision.request,
            spec,
            approval,
            design,
            plan,
            task_id=task_id,
            repository=str(facts.workspace.repository_root),
            base_ref=base_ref,
            max_attempts=retry_policy.execution_limit,
            retry_policy=retry_policy,
            interruption_continuation_policy=interruption_policy,
            engineering_policy=engineering_policy,
            created_at=checkpoint.checkpointed_at,
            constraints=constraints,
            owner="project-manager",
            labels=("ai-delivery", "serial-v0.1"),
        )
        risk = _maximum_risk(phase.risk for phase in plan.phases)
        work_item = WorkItem(
            task_id=task.id,
            repository_id=preparation.repository_id,
            status=WorkItemStatus.READY,
            priority=500,
            risk=risk,
            required_capabilities=tuple(
                sorted(
                    {
                        capability
                        for phase in plan.phases
                        for capability in phase.required_capabilities
                    }
                )
            ),
            created_at=checkpoint.checkpointed_at,
            updated_at=checkpoint.checkpointed_at,
        )
        agents, policy = self._workforce()
        workforce_store = FileTeamWorkforceStore(self._organization)
        policy = workforce_store.put_policy(policy, versioned=True)
        agents = tuple(workforce_store.put_agent(agent) for agent in agents)
        snapshot = DispatchWorkforceSnapshot.create(
            repository_id=preparation.repository_id,
            task_id=task.id,
            work_item=work_item,
            agents=agents,
            model_policies=(policy,),
        )
        authority = MySqlDispatchAuthority(
            self._dsn,
            request_revisions=facts.product,
            planner_records=facts.planning,
        )
        authority.seed_snapshot(snapshot)
        current_snapshot = authority.current_snapshot(
            repository_id=preparation.repository_id,
            task_id=task.id,
        )
        router = ModelRouter(
            route_context_capacities={
                (route.provider, route.model): 2_000_000 for route in policy.routes
            }
        )
        scheduler = PortfolioScheduler()
        preview = PlanningPreviewService(
            scheduler=scheduler,
            model_router=router,
        ).preview(
            task=task,
            work_item=current_snapshot.work_item,
            execution_plan=plan,
            agents=current_snapshot.agents,
            active_leases=current_snapshot.active_leases,
            assignments=current_snapshot.assignments,
            policies=current_snapshot.model_policies,
            previewed_at=checkpoint.checkpointed_at,
        )
        stage_authorization = ProjectStageAdvancer().advance_stage(
            StageAdvanceRequest(
                target=ProjectStage.DELIVERY_DISPATCH,
                preparation=preparation,
                project_request=ready_revision.request,
                product_spec=spec,
                product_approval=approval,
                technical_design=design,
                execution_plan=plan,
            ),
            authorized_at=checkpoint.checkpointed_at,
        )
        request = CommitDispatchRequest(
            preparation=preparation,
            project_request=ready_revision.request,
            product_spec=spec,
            product_approval=approval,
            technical_design=design,
            execution_plan=plan,
            ready_request_revision=ready_revision,
            planner_run_record=planner_run,
            planner_checkpoint=planner_checkpoint,
            stage_authorization=stage_authorization,
            planning_preview=preview,
            task_id=task.id,
            repository=str(facts.workspace.repository_root),
            base_ref=base_ref,
            max_attempts=retry_policy.execution_limit,
            retry_policy=retry_policy,
            interruption_continuation_policy=interruption_policy,
            engineering_policy=engineering_policy,
            task_created_at=checkpoint.checkpointed_at,
            committed_at=checkpoint.checkpointed_at + timedelta(seconds=1),
            constraints=constraints,
            owner="project-manager",
            labels=("ai-delivery", "serial-v0.1"),
        )
        return ManagerDispatchService(
            scheduler=scheduler,
            model_router=router,
            authority=authority,
            request_revisions=facts.product,
            planner_records=facts.planning,
        ).commit_dispatch(request)

    def _run_delivery(self, checkpoint: ProjectDeliveryCheckpoint) -> RetryResult:
        facts = self._facts_for_checkpoint(checkpoint)
        authority = MySqlDispatchAuthority(
            self._dsn,
            request_revisions=facts.product,
            planner_records=facts.planning,
        )
        dispatch = authority.get_allocation(cast(str, checkpoint.dispatch_commit_id))
        spec = facts.product.find_product_spec(cast(str, checkpoint.product_spec_id))
        design = facts.design.get_run(_designer_run_id(checkpoint.delivery_id)).technical_design
        if spec is None or design is None:
            raise ValueError("delivery plan inputs are missing")
        extra_context = (
            _continuation_context(self._config, facts, dispatch)
            if isinstance(dispatch, ContinuationDispatchRecord)
            else ()
        )
        route_scope = None
        if isinstance(dispatch, RecoveryDispatchRecord):
            from ai_software_engineer.recovery.context import (
                preserved_prerequisite_context,
                recovery_context_sources,
            )
            from ai_software_engineer.recovery.entry import (
                _require_seed_recovery_route,
                open_recovery_plan,
            )
            from ai_software_engineer.recovery.inherited_input import require_plan_inherited_inputs
            from ai_software_engineer.recovery.store import FileRecoveryStore

            recovery_root = facts.workspace.root / "state" / f"recovery-{checkpoint.delivery_id}"
            recovery_store, recovery_plan = open_recovery_plan(
                self._config, recovery_root / f"plan-{dispatch.recovery_plan_sha256}.json"
            )
            recovery_plan.require_execution_supported()
            require_plan_inherited_inputs(self._config, self._environment, recovery_plan)
            sealed = recovery_store.get_task_record(recovery_plan.plan_sha256)
            if (
                sealed.task != dispatch.task
                or dispatch.recovery_task_record_sha256 != sealed.record_sha256
            ):
                raise ValueError("recovery context allocation changed")
            extra_context = recovery_context_sources(recovery_plan)
            repair_root = (
                facts.workspace.root / "state" / f"candidate-verification-{checkpoint.delivery_id}"
            )
            if repair_root.exists():
                extra_context = (
                    *preserved_prerequisite_context(
                        recovery_plan,
                        FileContextStore(facts.workspace.root / "contexts"),
                        FileRecoveryStore(repair_root, scope=recovery_plan.source.scope),
                    ),
                    *extra_context,
                )
            route_scope = (_require_seed_recovery_route(self._config),)
        result = self.run_prepared_allocation(
            dispatch,
            facts.preparation,
            spec,
            design,
            facts.planning.get_execution_plan(dispatch.execution_plan_id),
            extra_context=extra_context,
            route_scope=route_scope,
            requirement_id=checkpoint.delivery_id,
        )
        return result

    def _recovery_input_validator(
        self,
        dispatch: RecoveryDispatchRecord,
        sidecar: Path,
        resolver: StoredContextResolver,
        scheduled_input_validator: Callable[[AgentRequest, RecoveryPlan, ContextBundle], bool],
    ) -> Callable[[AgentRequest], None]:
        from ai_software_engineer.recovery.admission import reject_invalid_admission
        from ai_software_engineer.recovery.context import validate_reapply_context
        from ai_software_engineer.recovery.entry import open_recovery_plan
        from ai_software_engineer.recovery.inherited_input import require_plan_inherited_inputs

        @reject_invalid_admission
        def validate(request: AgentRequest) -> None:
            if request.role is not AgentRole.CODER:
                return
            delivery_id = dispatch.task.metadata.get("recovery_of_delivery_id")
            if not isinstance(delivery_id, str):
                raise ValueError("recovery input allocation has no Requirement binding")
            store, plan = open_recovery_plan(
                self._config,
                sidecar
                / "state"
                / f"recovery-{delivery_id}"
                / f"plan-{dispatch.recovery_plan_sha256}.json",
            )
            sealed = store.get_task_record(plan.plan_sha256)
            if (
                sealed.task != dispatch.task
                or sealed.record_sha256 != dispatch.recovery_task_record_sha256
            ):
                raise ValueError("recovery input allocation changed")
            require_plan_inherited_inputs(self._config, self._environment, plan)
            context = resolver.get_context(request.context_manifest_id)
            if (context.task_id, context.role, context.attempt, context.source_revision) != (
                request.task_id,
                request.role,
                request.attempt,
                request.source_revision,
            ):
                raise ValueError("recovery input Context changed its request binding")
            if not scheduled_input_validator(request, plan, context):
                validate_reapply_context(plan, context)

        return validate

    def run_prepared_allocation(
        self,
        dispatch: DeliveryAllocation,
        preparation: PrepareProjectResult,
        spec: ProductSpec,
        design: TechnicalDesign,
        plan: ExecutionPlan,
        *,
        route_adapters: DeliveryRouteAdapterFactory | None = None,
        extra_context: tuple[ContextSource, ...] = (),
        route_scope: tuple[ProviderRouteConfig, ...] | None = None,
        requirement_id: str | None = None,
    ) -> RetryResult:
        """Trusted composition after native or recovery allocation authorization."""
        facts = self._facts(preparation)
        if dispatch.repository_id != facts.workspace.repository_id:
            raise ValueError("allocation and preparation project mismatch")
        paths = _runtime_paths(facts.workspace)
        repository = MySqlTaskRepository(self._dsn)
        try:
            DispatchTaskMaterializer(repository).materialize(dispatch)
        finally:
            repository.close()
        from ai_software_engineer.manager.queue_capacity import production_role_queue
        from ai_software_engineer.manager.queued_delivery import ApprovedRoleDispatch
        from ai_software_engineer.work_queue.worker import (
            AcceptedArtifactStore,
            QueuedDeliverySupervisor,
            WorkerDeliveryFailureControl,
            WorkerExecutionGuard,
            WorkerKnowledgeWait,
        )

        queue = self._role_queue or production_role_queue(self._dsn)
        from ai_software_engineer.knowledge.store import KnowledgeRecordStore
        from ai_software_engineer.manager.recovery_input_schedule import (
            RecoveryInputScheduleDecision,
            require_consumed_recovery_input_schedule,
        )

        schedule_root = facts.workspace.directory("state") / "delivery-waits"

        def scheduled_recovery_input(
            task: Task,
        ) -> tuple[RecoveryPlan, RecoveryInputScheduleDecision] | None:
            if not isinstance(dispatch, RecoveryDispatchRecord):
                return None
            if not schedule_root.is_dir():
                if queue.consumed_recovery_input_resolution(task.id) is not None:
                    raise ValueError("consumed recovery input has no decision store")
                return None
            delivery_id = dispatch.task.metadata.get("recovery_of_delivery_id")
            if not isinstance(delivery_id, str):
                raise ValueError("recovery input allocation has no Requirement binding")
            from ai_software_engineer.recovery.entry import open_recovery_plan

            _, recovery_plan = open_recovery_plan(
                self._config,
                facts.workspace.root
                / "state"
                / f"recovery-{delivery_id}"
                / f"plan-{dispatch.recovery_plan_sha256}.json",
            )
            schedule = require_consumed_recovery_input_schedule(
                queue,
                KnowledgeRecordStore(schedule_root, read_only=True),
                recovery_plan,
                dispatch,
                task,
            )
            return (recovery_plan, schedule) if schedule is not None else None

        approved = ApprovedRoleDispatch(
            queue,
            dispatch,
            plan,
            FileTeamWorkforceStore(self._organization),
            facts.workspace.repository_root,
            proxy_base_url=self._config.codex_cli_proxy_base_url,
        )
        worker_guard = WorkerExecutionGuard()
        from ai_software_engineer.learning_auto_collection import optional_learning_collector
        from ai_software_engineer.learning_work_items import (
            LEARNING_COLLECTION_DIRECTORY,
            optional_learning_registrar,
        )

        learning_root = facts.workspace.directory("state") / LEARNING_COLLECTION_DIRECTORY
        accepted_artifacts = AcceptedArtifactStore(
            FileArtifactStore(paths.artifacts),
            queue,
            dispatch.task_id,
            worker_guard,
            learning_registrar=optional_learning_registrar(
                learning_root,
                team_id=self._config.team_id,
                project_id=facts.workspace.manifest.project_id,
                repository_id=facts.workspace.repository_id,
                task_id=dispatch.task_id,
                enabled=self._config.execution_retry_policy.automatic_learning_collection,
            ),
            learning_collector=optional_learning_collector(
                learning_root,
                open_team=self._learning_team_opener(),
                team_id=self._config.team_id,
                project_id=facts.workspace.manifest.project_id,
                repository_id=facts.workspace.repository_id,
                task_id=dispatch.task_id,
                enabled=self._config.execution_retry_policy.automatic_learning_collection,
            ),
        )
        definitions = _agent_definitions(
            dispatch, _task_commands(facts.profile), state_root=facts.workspace.directory("state")
        )
        plan_adapter = ExecutionPlanAgentAdapter(
            task=dispatch.task,
            product_spec=spec,
            technical_design=design,
            execution_plan=plan,
            agent_id=definitions[AgentRole.ORCHESTRATOR].id,
            agent_version=definitions[AgentRole.ORCHESTRATOR].version,
            created_at=dispatch.committed_at,
        )
        resolver = StoredContextResolver(
            FileContextStore(paths.contexts),
            accepted_artifacts,
        )
        selected_adapters = (
            route_adapters
            or self._delivery_route_adapters
            or ConfiguredDeliveryRouteAdapterFactory()
        )
        interruption_control = None
        active_runtime: RuntimeSession | None = None
        from ai_software_engineer.manager.baseline_store import FileExecutionBaselineStore
        from ai_software_engineer.manager.execution_baseline import (
            StoredCoderExecutionInputResolver,
        )

        baseline_inputs = StoredCoderExecutionInputResolver(
            FileExecutionBaselineStore(
                facts.workspace.directory("state") / "execution-baselines" / dispatch.task_id,
            )
        )

        def current_task() -> Task:
            if active_runtime is None:
                raise ValueError("delivery runtime is not bound")
            return active_runtime.task_repository.get(dispatch.task_id)

        def retained_source_paths(request: AgentRequest, root: Path) -> tuple[str, ...]:
            worker_guard.check()
            task = current_task()
            source = baseline_inputs.current(task, implementation=None, progress=None)
            if (
                request.execution_baseline_sha256
                != (source.baseline.binding_sha256 if source.baseline is not None else None)
                or request.task_id != task.id
                or request.role is not AgentRole.CODER
            ):
                raise ValueError("保留源码没有当前需求与执行基线的精确绑定")
            return baseline_inputs.retained_source_paths(
                task, workspace_root=root, permissions=request.permissions
            )

        native_registry = None
        if isinstance(selected_adapters, ConfiguredDeliveryRouteAdapterFactory):
            selected_adapters = selected_adapters.with_execution_guard(
                worker_guard
            ).with_baseline_verifier(baseline_inputs)
            from ai_software_engineer.git.candidate_commit import (
                CandidateCommitSkill,
                GitCandidateCommitSkill,
            )
            from ai_software_engineer.role_workspace import RoleWorktreeBinding

            def candidate_commit(
                role_binding: RoleWorktreeBinding, definition: AgentDefinition
            ) -> CandidateCommitSkill:
                worker_guard.check()
                claim = worker_guard.lease.claim if worker_guard.lease is not None else None
                task = current_task()
                if (
                    claim is None
                    or claim.work_item.task_id != task.id
                    or claim.work_item.role is not AgentRole.CODER
                    or definition.role is not AgentRole.CODER
                    or role_binding.worktree.task_id != task.id
                ):
                    raise ValueError("候选源码没有当前真实 Coder claim")
                paths = baseline_inputs.retained_source_paths(
                    task,
                    workspace_root=role_binding.worktree.path,
                    permissions=definition.permissions,
                )
                return GitCandidateCommitSkill(
                    role_binding.worktree.path,
                    environment=self._environment,
                    retained_source_paths=paths,
                )

            selected_adapters = selected_adapters.with_candidate_commit_factory(candidate_commit)
            if baseline_inputs.store is not None and baseline_inputs.store.bindings_for_task(
                dispatch.task_id
            ):
                from ai_software_engineer.git import GitWorktreeManager
                from ai_software_engineer.manager.baseline_admission import (
                    BaselineInitialWorkspaceAdmission,
                )

                selected_adapters = selected_adapters.with_initial_workspace_admission(
                    BaselineInitialWorkspaceAdmission(
                        inputs=baseline_inputs,
                        task_reader=current_task,
                        artifacts=accepted_artifacts,
                        guard=worker_guard,
                        git=GitWorktreeManager(
                            facts.workspace.repository_root,
                            Path(self._config.platform_root).expanduser().resolve()
                            / "worktrees"
                            / dispatch.repository_id,
                            branch_names={dispatch.task_id: dispatch.task.branch_name},
                        ),
                    ),
                )
            if dispatch.task.engineering_policy is not None:
                from ai_software_engineer.manager.native_verification_facts import (
                    ProductionNativeVerificationFacts,
                )

                if requirement_id is None:
                    raise ValueError("native verification requires a verified Requirement identity")
                native_registry = self._native_verifier(
                    facts,
                    dispatch.task,
                    requirement_id,
                    inputs_reader=ProductionNativeVerificationFacts(
                        task_reader=current_task,
                        artifacts=accepted_artifacts,
                        contexts=FileContextStore(paths.contexts),
                        guard=worker_guard,
                        definitions=definitions,
                        worktrees_root=Path(self._config.platform_root).expanduser().resolve()
                        / "worktrees",
                        repository_id=dispatch.repository_id,
                        inputs=baseline_inputs,
                    ),
                )
                selected_adapters = selected_adapters.with_registered_verifier(native_registry)

                from ai_software_engineer.agents.execution import ExecutionGuard
                from ai_software_engineer.agents.verification_output import (
                    TrustedStaticQaMissingEntryOutputContract,
                    static_qa_missing_entry_output_contract,
                )
                from ai_software_engineer.manager.delivery_wait import (
                    DeliveryWaitRejected,
                    current_static_qa_for_claim,
                )

                def static_qa_contract(
                    request: AgentRequest,
                    workspace_root: Path,
                    execution_guard: ExecutionGuard | None,
                ) -> TrustedStaticQaMissingEntryOutputContract | None:
                    if request.role is not AgentRole.QA:
                        return None
                    if execution_guard is not worker_guard or active_runtime is None:
                        raise DeliveryWaitRejected("静态 QA 缺少当前受控 Worker 与运行时")
                    proof = current_static_qa_for_claim(
                        request=request,
                        guard=worker_guard,
                        workspace_root=workspace_root,
                        queue=queue,
                        repository=active_runtime.task_repository,
                        artifacts=accepted_artifacts,
                        sidecar_state=facts.workspace.directory("state"),
                    )
                    if proof is None:
                        return None
                    current_task = active_runtime.task_repository.get(request.task_id)
                    if digest(current_task.to_wire()) != proof.task_snapshot_sha256:
                        raise DeliveryWaitRejected("静态 QA 当前 Task 验收准则已变化")
                    return static_qa_missing_entry_output_contract(
                        request,
                        observation=proof.observation,
                        sealed_no_start_proof_sha256=proof.resolution.proof_sha256,
                        authority_sha256=proof.resolution.resolution_sha256,
                        claim_sha256=proof.claim_sha256,
                        all_criterion_ids=tuple(
                            criterion.id for criterion in current_task.acceptance_criteria
                        ),
                    )

                selected_adapters = selected_adapters.with_static_qa_contract_resolver(
                    static_qa_contract
                )
            if dispatch.task.interruption_continuation_policy is not None:
                from ai_software_engineer.git import GitWorktreeManager
                from ai_software_engineer.orchestration.continuation import NativeCoderContinuation
                from ai_software_engineer.orchestration.continuation_models import ContinuationScope
                from ai_software_engineer.orchestration.continuation_store import (
                    FileContinuationStore,
                )
                from ai_software_engineer.work_queue.models import QueueClaim

                if requirement_id is None:
                    raise ValueError("continuation requires a verified native Requirement identity")

                def current_revision() -> int:
                    if active_runtime is None:
                        raise ValueError("continuation runtime is not bound")
                    return active_runtime.task_repository.current_revision(dispatch.task_id)

                def current_claim() -> QueueClaim:
                    worker_guard.check()
                    assert worker_guard.lease is not None
                    return worker_guard.lease.claim

                def current_source_revision() -> str:
                    if active_runtime is None:
                        raise ValueError("continuation runtime is not bound")
                    from ai_software_engineer.domain.artifact import CoderProgressArtifact
                    from ai_software_engineer.orchestration.retry import _active_progress, _latest

                    values = accepted_artifacts.list_for_task(dispatch.task_id)
                    snapshot = current_task()
                    source = baseline_inputs.current(snapshot, implementation=None, progress=None)
                    implementation = _latest(
                        values,
                        ImplementationReportArtifact,
                        excluded_artifact_ids=source.superseded_artifact_ids,
                    )
                    progress = _latest(
                        values,
                        CoderProgressArtifact,
                        excluded_artifact_ids=source.superseded_artifact_ids,
                    )
                    return baseline_inputs.current(
                        snapshot,
                        implementation=implementation,
                        progress=_active_progress(progress, implementation, artifacts=values),
                    ).source_revision

                def resolved_receipts() -> tuple[str, ...]:
                    assert baseline_inputs.store is not None
                    bindings = baseline_inputs.store.bindings_for_task(dispatch.task_id)
                    return tuple(
                        sorted(
                            {
                                identity
                                for binding in bindings
                                for identity in binding.resolved_interruption_receipt_sha256s
                            }
                        )
                    )

                def validate_active_request(request: AgentRequest) -> None:
                    # Use the same persisted-artifact selectors as the serial
                    # orchestrator. Feedback/progress are authority-bearing input,
                    # never a reason to ban all prior role output.
                    from ai_software_engineer.domain.artifact import (
                        CoderProgressArtifact,
                        ImplementationReportArtifact,
                        PlanArtifact,
                        QaReportArtifact,
                        ReviewReportArtifact,
                    )
                    from ai_software_engineer.domain.coder_feedback import coder_feedback
                    from ai_software_engineer.domain.coder_work import (
                        CoderSliceRejected,
                        select_coder_work_slice,
                    )
                    from ai_software_engineer.domain.enums import ArtifactKind
                    from ai_software_engineer.orchestration.continuation_models import (
                        ContinuationRejected,
                    )
                    from ai_software_engineer.orchestration.retry import (
                        _active_progress,
                        _implementation_for_feedback,
                        _latest,
                    )

                    artifacts = accepted_artifacts.list_for_task(dispatch.task_id)
                    selected_plan = _latest(artifacts, PlanArtifact)
                    snapshot = current_task()
                    preliminary_source = baseline_inputs.current(
                        snapshot, implementation=None, progress=None
                    )
                    implementation = _implementation_for_feedback(
                        artifacts, source=preliminary_source
                    )
                    current_implementation = _latest(
                        artifacts,
                        ImplementationReportArtifact,
                        excluded_artifact_ids=preliminary_source.superseded_artifact_ids,
                    )
                    selected_progress = _latest(
                        artifacts,
                        CoderProgressArtifact,
                        excluded_artifact_ids=preliminary_source.superseded_artifact_ids,
                    )
                    selected_progress = _active_progress(
                        selected_progress, current_implementation, artifacts=artifacts
                    )
                    qa = _latest(artifacts, QaReportArtifact)
                    review = _latest(artifacts, ReviewReportArtifact)
                    if selected_plan is None:
                        raise ContinuationRejected(
                            "Coder continuation has no approved persisted plan"
                        )
                    inputs = (
                        selected_plan,
                        *coder_feedback(implementation, qa, review),
                        *((selected_progress,) if selected_progress is not None else ()),
                    )
                    expected_supersedes = {
                        ArtifactKind.CODER_PROGRESS: (
                            selected_progress.artifact_id if selected_progress is not None else None
                        ),
                        ArtifactKind.IMPLEMENTATION_REPORT: (
                            implementation.artifact_id if implementation is not None else None
                        ),
                    }
                    expected_progress_paths = (
                        tuple(sorted(item.path for item in selected_progress.content.changed_files))
                        if selected_progress is not None
                        else ()
                    )
                    snapshot = current_task()
                    coder_source = baseline_inputs.current(
                        snapshot,
                        implementation=implementation,
                        progress=selected_progress,
                    )
                    selected_progress = coder_source.active_progress
                    expected_supersedes[ArtifactKind.CODER_PROGRESS] = (
                        selected_progress.artifact_id
                        if selected_progress is not None
                        else coder_source.progress_supersedes
                    )
                    inputs = (
                        selected_plan,
                        *coder_feedback(implementation, qa, review),
                        *((selected_progress,) if selected_progress is not None else ()),
                    )
                    expected_progress_paths = (
                        tuple(sorted(item.path for item in selected_progress.content.changed_files))
                        if selected_progress is not None
                        else ()
                    )
                    # The old sealed request is rechecked after atomic budget
                    # reservation. Reconstruct only that prior execution identity;
                    # an actual invocation always binds the current reservation.
                    if request.attempt not in (snapshot.attempts, snapshot.attempts - 1):
                        raise ContinuationRejected(
                            "Coder slice has no current or sealed prior reservation"
                        )
                    slice_task = (
                        snapshot
                        if request.attempt == snapshot.attempts
                        else snapshot.model_copy(update={"attempts": request.attempt})
                    )
                    try:
                        expected_slice = select_coder_work_slice(
                            slice_task,
                            selected_plan,
                            attempt=request.attempt,
                            source_revision=request.source_revision,
                            progress=selected_progress,
                        )
                    except CoderSliceRejected as error:
                        raise ContinuationRejected(
                            "Coder slice does not match current approved work"
                        ) from error
                    if (
                        request.work_slice != expected_slice
                        or request.execution_base_ref
                        != (coder_source.execution_base_ref if coder_source.baseline else None)
                        or request.execution_baseline_sha256
                        != (coder_source.baseline.binding_sha256 if coder_source.baseline else None)
                        or request.role is not AgentRole.CODER
                        or request.task_id != dispatch.task_id
                        or request.permissions != definitions[AgentRole.CODER].permissions
                        or request.source_revision != current_source_revision()
                        or request.input_artifact_ids != tuple(item.artifact_id for item in inputs)
                        or request.expected_parent_artifact_ids
                        != tuple(item.artifact_id for item in inputs)
                        or request.expected_supersedes_by_kind != expected_supersedes
                        or request.continuation_checkpoint_id
                        != (
                            selected_progress.artifact_id if selected_progress is not None else None
                        )
                        or request.continuation_changed_paths != expected_progress_paths
                    ):
                        raise ContinuationRejected(
                            "Coder request changed current feedback or progress authority"
                        )

                continuation_root = facts.workspace.directory("state") / "continuations"
                if any(
                    path.is_symlink() for path in (continuation_root, *continuation_root.parents)
                ):
                    raise ValueError("continuation parent must not contain symlinks")
                continuation_root.mkdir(mode=0o700, exist_ok=True)
                interruption_control = NativeCoderContinuation(
                    scope=ContinuationScope(
                        team_id=self._config.team_id,
                        project_id=facts.workspace.manifest.project_id,
                        repository_id=dispatch.repository_id,
                        requirement_id=requirement_id,
                        dispatch_sha256=dispatch.dispatch_sha256,
                    ),
                    store=FileContinuationStore.initialize(
                        continuation_root / dispatch.task_id, task_id=dispatch.task_id
                    ),
                    git_workspace=GitWorktreeManager(
                        facts.workspace.repository_root,
                        Path(self._config.platform_root).expanduser().resolve()
                        / "worktrees"
                        / str(dispatch.repository_id),
                        branch_names={dispatch.task_id: dispatch.task.branch_name},
                    ),
                    guard=worker_guard,
                    current_task=current_task,
                    current_revision=current_revision,
                    claim=current_claim,
                    has_accepted_output=lambda: any(
                        item.producer.role is not AgentRole.ORCHESTRATOR
                        for item in accepted_artifacts.list_for_task(dispatch.task_id)
                    ),
                    has_accepted_output_for_request=lambda request: any(
                        item.producer.run_id == request.run_id
                        and item.context_manifest_id == request.context_manifest_id
                        for item in accepted_artifacts.list_for_task(dispatch.task_id)
                    ),
                    current_source_revision=current_source_revision,
                    validate_active_request=validate_active_request,
                    resolved_interruption_receipts=resolved_receipts,
                    retained_source_paths=retained_source_paths,
                    clock=lambda: datetime.now(UTC),
                )
                selected_adapters = selected_adapters.with_interruption_control(
                    interruption_control
                )
            from ai_software_engineer.agents.workspace_admission import (
                ConditionalWorkspaceAdmission,
                InitialWorkspaceAdmission,
            )
            from ai_software_engineer.git import GitWorktreeManager
            from ai_software_engineer.manager.rejected_output_checkpoint import (
                RejectedCoderOutputAdmission,
            )

            def rejected_output_claim() -> QueueClaim:
                worker_guard.check()
                assert worker_guard.lease is not None
                return worker_guard.lease.claim

            def wrap_rejected_output_admission(
                delegate: InitialWorkspaceAdmission | None,
            ) -> InitialWorkspaceAdmission:
                admission = RejectedCoderOutputAdmission(
                    state=facts.workspace.directory("state"),
                    git=GitWorktreeManager(
                        facts.workspace.repository_root,
                        Path(self._config.platform_root).expanduser().resolve()
                        / "worktrees"
                        / dispatch.repository_id,
                        branch_names={dispatch.task_id: dispatch.task.branch_name},
                    ),
                    task_reader=current_task,
                    claim_reader=rejected_output_claim,
                    retry_reader=queue.rejected_output_retry,
                )
                return ConditionalWorkspaceAdmission(
                    lambda request: (
                        admission
                        if request.role is AgentRole.CODER
                        and queue.rejected_output_retry(rejected_output_claim().work_item.id)
                        is not None
                        else delegate
                    )
                )

            selected_adapters = selected_adapters.wrap_initial_workspace_admission(
                wrap_rejected_output_admission
            )
            from ai_software_engineer.manager.rejected_knowledge_draft import (
                RejectedKnowledgeDraftAdmission,
            )

            def wrap_rejected_knowledge_admission(
                delegate: InitialWorkspaceAdmission | None,
            ) -> InitialWorkspaceAdmission:
                admission = RejectedKnowledgeDraftAdmission(
                    state=facts.workspace.directory("state"),
                    git=GitWorktreeManager(
                        facts.workspace.repository_root,
                        Path(self._config.platform_root).expanduser().resolve()
                        / "worktrees"
                        / dispatch.repository_id,
                        branch_names={dispatch.task_id: dispatch.task.branch_name},
                    ),
                    task_reader=current_task,
                    claim_reader=rejected_output_claim,
                    retry_reader=queue.rejected_knowledge_retry,
                )

                def select(request: AgentRequest) -> InitialWorkspaceAdmission | None:
                    if request.role is AgentRole.CODER:
                        evidence = queue.rejected_knowledge_retry(
                            rejected_output_claim().work_item.id
                        )
                        if evidence is not None and evidence.current_draft_sha256 is not None:
                            return admission
                    return delegate

                return ConditionalWorkspaceAdmission(select)

            selected_adapters = selected_adapters.wrap_initial_workspace_admission(
                wrap_rejected_knowledge_admission
            )

        def validate_scheduled_context(
            request: AgentRequest, recovery_plan: RecoveryPlan, context: ContextBundle
        ) -> bool:
            if request.role is not AgentRole.CODER or initial_schedule is None:
                return False
            from ai_software_engineer.recovery.bounded_input import (
                validate_scheduled_reapply_context,
            )

            selected = scheduled_source_index(current_task(), request.attempt)
            if selected is None:
                raise ValueError("scheduled Coder input is missing")
            current_plan, decision, index = selected
            if current_plan.plan_sha256 != recovery_plan.plan_sha256:
                raise ValueError("scheduled Coder input changed its recovery Plan")
            validate_scheduled_reapply_context(
                current_plan, decision.schedule_sha256, index, context
            )
            return True

        def validate_candidate_coverage(request: AgentRequest) -> None:
            if request.role is not AgentRole.CODER or initial_schedule is None:
                return
            from ai_software_engineer.git import WorkspacePolicyError
            from ai_software_engineer.recovery.bounded_input import (
                complete_reapply_source_refs,
            )

            try:
                selected = scheduled_source_index(current_task(), request.attempt)
                if selected is None:
                    raise ValueError("scheduled recovery candidate has no current input")
                recovery_plan, _, index = selected
                if index != len(complete_reapply_source_refs(recovery_plan)) - 1:
                    raise ValueError("scheduled recovery candidate has uncovered sources")
                context = resolver.get_context(request.context_manifest_id)
                validate_scheduled_context(request, recovery_plan, context)
            except (ValueError, RuntimeError) as error:
                raise WorkspacePolicyError("scheduled recovery candidate input changed") from error

        if isinstance(selected_adapters, ConfiguredDeliveryRouteAdapterFactory):
            selected_adapters = selected_adapters.with_candidate_precommit_validator(
                validate_candidate_coverage
            )
        adapter = DispatchDeliveryAgentAdapter(
            dispatch=dispatch,
            definitions=definitions,
            plan_adapter=plan_adapter,
            config=self._config,
            repository_root=facts.workspace.repository_root,
            repository_workspace_root=facts.workspace.root,
            context_resolver=resolver,
            environment=self._environment,
            route_adapters=selected_adapters,
            route_scope=route_scope,
            route_validator=approved.validate_routes,
            recovery_input_validator=(
                self._recovery_input_validator(
                    dispatch, facts.workspace.root, resolver, validate_scheduled_context
                )
                if isinstance(dispatch, RecoveryDispatchRecord)
                else None
            ),
        )
        primary = self._config.routes_for(TeamRole.CODER)[0]
        delivery_sources = (*self._delivery_context_sources, *extra_context)
        initial_schedule = scheduled_recovery_input(dispatch.task)
        if initial_schedule is not None:
            _, decision = initial_schedule
            replaced = {"recovery.origin", *(source.source_id for source in decision.sources)}
            delivery_sources = tuple(
                source for source in delivery_sources if source.source_id not in replaced
            )
        native_epoch = baseline_inputs.native_rule_epoch(
            baseline_inputs.current(dispatch.task, implementation=None, progress=None)
        )
        if (
            isinstance(dispatch, ContinuationDispatchRecord)
            and dispatch.continuation_kind == "pre_execution_restart"
        ):
            # Parent context is frozen in the restart plan and may also be supplied by
            # the joint runtime. Identical sources coalesce; a changed source fails closed.
            unique_sources: dict[str, ContextSource] = {}
            for source in delivery_sources:
                if (
                    source.source_id in unique_sources
                    and unique_sources[source.source_id] != source
                ):
                    raise ValueError("restart frozen source differs from current joint context")
                unique_sources[source.source_id] = source
            delivery_sources = tuple(unique_sources.values())
        if native_epoch is not None:
            delivery_sources = execution_native_rule_sources(
                delivery_sources, native_epoch, profile=facts.profile
            )
        elif isinstance(dispatch, (ContinuationDispatchRecord, RecoveryDispatchRecord)):
            delivery_sources = rebind_native_rule_sources(
                facts.workspace.repository_root,
                facts.profile,
                delivery_sources,
                source_revision=dispatch.task.base_ref,
            )
        runtime_config = RuntimeConfig(
            endpoint="https://runtime.invalid/v1/responses",
            model=primary.model,
            api_key_required=False,
            context_max_input_tokens=PRODUCTION_DELIVERY_CONTEXT_BUDGET.max_input_tokens,
            token_budget=_delivery_token_budget(),
            paths=paths,
            persistence=RuntimePersistence(
                backend="mysql",
                mysql_dsn_env=self._config.database.dsn_env,
            ),
            context_sources=(
                *delivery_sources,
                repository_profile_context(facts.profile),
                ContextSource(
                    source_id="project.baseline",
                    uri=f"baseline://{facts.baseline.repository_id}/{facts.baseline.baseline_sha256}",
                    content=json.dumps(
                        facts.baseline.to_wire(), ensure_ascii=False, sort_keys=True
                    ),
                    priority=10,
                    required=True,
                ),
            ),
            max_retries=0,
        )
        from ai_software_engineer.context import ContextBudget
        from ai_software_engineer.knowledge.audit import KnowledgeHumanActionRecorder
        from ai_software_engineer.knowledge.delivery import KnowledgeDeliveryGate
        from ai_software_engineer.knowledge.runtime import (
            KnowledgeRunContextBuilder,
            StaticQaKnowledgeScope,
        )
        from ai_software_engineer.orchestration.context import FileRunContextBuilder

        contexts = FileContextStore(paths.contexts)
        knowledge_records = KnowledgeRecordStore(facts.workspace.root / "knowledge" / "runs")
        audit_stores = [knowledge_records]
        requirement_id = None
        for source in runtime_config.context_sources:
            if source.uri.startswith("joint://"):
                requirement_id = source.uri.split("/")[2]
                requirement_records = (
                    facts.workspace.root.parent.parent
                    / "requirements"
                    / requirement_id
                    / "knowledge"
                )
                if requirement_records.is_dir():
                    audit_stores.append(KnowledgeRecordStore(requirement_records))

        from ai_software_engineer.work_queue.models import QueueClaim

        def knowledge_claim() -> QueueClaim:
            worker_guard.check()
            assert worker_guard.lease is not None
            return worker_guard.lease.claim

        def claimed_context() -> ContextSource:
            claim = knowledge_claim()
            verifier_context: dict[str, object] = {}
            if claim.work_item.role in {AgentRole.QA, AgentRole.REVIEWER}:
                verifier_rerun = queue.rejected_verifier_retry(claim.work_item.id)
                if verifier_rerun is not None:
                    from ai_software_engineer.manager.rejected_verifier_output import (
                        verify_rejected_verifier_rerun_claim,
                    )

                    verify_rejected_verifier_rerun_claim(
                        evidence=verifier_rerun,
                        claim=claim,
                        task=current_task(),
                        accepted=queue.accepted(claim.work_item.task_id),
                    )
                    verifier_context = {
                        "rejected_verifier_output": {
                            "previous_run_id": verifier_rerun.previous_run_id,
                            "candidate_revision": verifier_rerun.candidate_revision,
                            "instruction": (
                                "原审查执行的输出未通过平台契约, 未被接纳。"
                                "本次为经工程授权的同一候选重新审查; "
                                "旧输出不是本次结论或任何验收通过的证明。"
                            ),
                        }
                    }
            rejected = queue.rejected_output_retry(claim.work_item.id)
            rejected_context = (
                {
                    "rejected_output": {
                        "checkpoint_sha256": rejected.checkpoint_sha256,
                        "rejection_code": rejected.rejection_code,
                        "previous_run_id": rejected.previous_run_id,
                        "rejected_artifact_id": rejected.rejected_artifact_id,
                        "previous_expected_sequence": rejected.expected_sequence,
                        "previous_reported_sequence": rejected.reported_sequence,
                        "next_progress_sequence": claim.work_item.attempt,
                        "instruction": (
                            "原进度报告的轮次编号与原执行不符, 不能接纳为 checkpoint。"
                            "完整合法开发草稿已核验并保留, 请继续原需求; "
                            "重新生成报告时 checkpoint_sequence 必须等于当前 request.attempt。"
                            "旧报告及其测试声明不是本次执行或验收通过的证明。"
                        ),
                    }
                }
                if rejected is not None
                else {}
            )
            return ContextSource(
                source_id="execution.claim",
                uri=f"claim://{claim.lease.id}",
                content=json.dumps(
                    {
                        "task_id": claim.work_item.task_id,
                        "work_item_id": claim.work_item.id,
                        "lease_id": claim.lease.id,
                        "assignment_id": claim.assignment.id,
                        "dispatch_sequence": claim.work_item.dispatch_sequence,
                        "role": claim.work_item.role.value,
                        "attempt": claim.work_item.attempt,
                        "checkpoint_sequence": claim.work_item.checkpoint_sequence,
                        **rejected_context,
                        **verifier_context,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                roles=(claim.work_item.role,),
                priority=5,
                required=True,
            )

        def scheduled_source_index(
            task: Task, attempt: int
        ) -> tuple[RecoveryPlan, RecoveryInputScheduleDecision, int] | None:
            if initial_schedule is None:
                return None
            from ai_software_engineer.recovery.bounded_input import (
                accepted_reapply_source_index,
            )

            worker_guard.check()
            claim = knowledge_claim()
            if (
                claim.work_item.task_id != task.id
                or claim.work_item.role is not AgentRole.CODER
                or claim.work_item.attempt != attempt
                or active_runtime is None
            ):
                raise ValueError("scheduled Coder source has no current claim and Task")
            fresh = scheduled_recovery_input(task)
            if fresh is None or fresh[1].schedule_sha256 != initial_schedule[1].schedule_sha256:
                raise ValueError("scheduled Coder input decision changed")
            recovery_plan, decision = fresh
            index = accepted_reapply_source_index(
                recovery_plan,
                decision.schedule_sha256,
                queue.accepted(task.id),
                active_runtime.task_repository.list_events(task.id),
                FileArtifactStore(paths.artifacts, read_only=True),
                contexts,
                retired_rejected_outputs=queue.retired_rejected_outputs(task.id),
                lineage=queue,
            )
            return recovery_plan, decision, index

        def scheduled_source_selector(
            task: Task,
            agent: AgentDefinition,
            attempt: int,
            _artifacts: tuple[Artifact, ...],
        ) -> tuple[ContextSource, ...]:
            if agent.role is not AgentRole.CODER or initial_schedule is None:
                return ()
            from ai_software_engineer.recovery.bounded_input import (
                scheduled_reapply_context_sources,
            )

            selected = scheduled_source_index(task, attempt)
            if selected is None:
                raise ValueError("scheduled Coder source is missing")
            recovery_plan, decision, index = selected
            return scheduled_reapply_context_sources(recovery_plan, decision.schedule_sha256, index)

        run_contexts = FileRunContextBuilder(
            facts.workspace.repository_root,
            sources=(
                native_rule_prompt_sources(runtime_config.context_sources)
                if isinstance(selected_adapters, ConfiguredDeliveryRouteAdapterFactory)
                else runtime_config.context_sources
            ),
            context_store=contexts,
            claim_context=claimed_context,
            source_selector=scheduled_source_selector,
            budget=ContextBudget(
                max_input_tokens=runtime_config.context_max_input_tokens,
                reserved_output_tokens=4_000,
            ),
        )
        from ai_software_engineer.orchestration.execution_baseline import BaselineRunContextBuilder

        baseline_contexts = BaselineRunContextBuilder(
            run_contexts,
            contexts=contexts,
            resolver=baseline_inputs,
            native_sources=runtime_config.context_sources,
        )

        def static_qa_knowledge_scope(
            task: Task,
            agent: AgentDefinition,
            attempt: int,
            candidate_revision: str | None,
            input_artifacts: tuple[Artifact, ...],
            base: ContextBundle,
        ) -> StaticQaKnowledgeScope | None:
            if agent.role is not AgentRole.QA or task.engineering_policy is None:
                return None
            if active_runtime is None:
                raise ValueError("static QA knowledge scope requires the current runtime")
            from ai_software_engineer.agents.verification_output import StaticQaMissingEntry
            from ai_software_engineer.artifacts import artifact_digest
            from ai_software_engineer.knowledge.claim_identity import claim_identity_sha256
            from ai_software_engineer.manager.delivery_wait import (
                StaticQaPreContextIdentity,
                current_static_qa_for_claim,
            )

            proof = current_static_qa_for_claim(
                request=StaticQaPreContextIdentity(
                    task_id=task.id,
                    role=agent.role,
                    attempt=attempt,
                    source_revision=base.source_revision,
                ),
                guard=worker_guard,
                workspace_root=Path(task.repository),
                queue=queue,
                repository=active_runtime.task_repository,
                artifacts=accepted_artifacts,
                sidecar_state=facts.workspace.directory("state"),
            )
            if proof is None:
                return None
            claim = knowledge_claim()
            if (
                invocation_control.records.find(
                    "invocation-starts", claim.work_item.id, DeliveryInvocationStart
                )
                is not None
            ):
                raise ValueError("static QA knowledge scope cannot follow a started invocation")
            observation = proof.observation
            parents = {item.artifact_id: item for item in input_artifacts}
            plan_artifact = parents.get(observation.plan_artifact_id)
            implementation_artifact = parents.get(observation.implementation_artifact_id)
            if (
                candidate_revision != observation.candidate_revision
                or len(parents) != len(input_artifacts)
                or not isinstance(plan_artifact, PlanArtifact)
                or not isinstance(implementation_artifact, ImplementationReportArtifact)
                or artifact_digest(plan_artifact) != observation.plan_artifact_sha256
                or artifact_digest(implementation_artifact)
                != observation.implementation_artifact_sha256
            ):
                raise ValueError("static QA knowledge scope changed its candidate or parents")
            by_path: dict[str, list[str]] = {}
            nodes_by_path: dict[str, list[str]] = {}
            for entry in observation.missing:
                criteria = by_path.setdefault(entry.path, [])
                for criterion_id in entry.requirement.criterion_ids:
                    if criterion_id not in criteria:
                        criteria.append(criterion_id)
                if entry.node_id is not None:
                    nodes = nodes_by_path.setdefault(entry.path, [])
                    if entry.node_id not in nodes:
                        nodes.append(entry.node_id)
            return StaticQaKnowledgeScope(
                task_id=task.id,
                source_revision=base.source_revision,
                attempt=attempt,
                claim_sha256=proof.claim_sha256,
                claim_identity_sha256=claim_identity_sha256(claim),
                authority_sha256=proof.resolution.resolution_sha256,
                observation_sha256=observation.observation_sha256,
                proof_sha256=proof.resolution.proof_sha256,
                plan_artifact_id=observation.plan_artifact_id,
                implementation_artifact_id=observation.implementation_artifact_id,
                missing=tuple(
                    StaticQaMissingEntry(
                        path=path,
                        criterion_ids=tuple(criteria),
                        node_ids=tuple(nodes_by_path[path]) if path in nodes_by_path else None,
                    )
                    for path, criteria in by_path.items()
                ),
            )

        knowledge_contexts = (
            KnowledgeRunContextBuilder(
                baseline_contexts,
                contexts=contexts,
                clients=_with_route_overrides(
                    ConfiguredStructuredClientFactory(self._config, self._environment),
                    model_route_override_root(facts.workspace.root),
                ),
                repository_root=facts.workspace.repository_root,
                records=knowledge_records,
                team_id=self._config.team_id,
                project_id=facts.workspace.manifest.project_id,
                repository_id=facts.workspace.repository_id,
                sources=runtime_config.context_sources,
                wait_port=WorkerKnowledgeWait(worker_guard, knowledge_records),
                invocation_claim=knowledge_claim,
                invocation_timeout=queue.knowledge_timeout,
                static_qa_scope=static_qa_knowledge_scope,
            )
            if isinstance(selected_adapters, ConfiguredDeliveryRouteAdapterFactory)
            else baseline_contexts
        )
        failure_control = WorkerDeliveryFailureControl(worker_guard)
        invocation_control = DurableInvocationControl(
            KnowledgeRecordStore(facts.workspace.directory("state") / "invocations"),
            worker_guard,
        )
        preflight_records = KnowledgeRecordStore(
            facts.workspace.directory("state") / "delivery-preflight"
        )
        from ai_software_engineer.manager.preflight_gate import PreflightInvocationControl
        from ai_software_engineer.work_queue.preparation_resume import (
            static_qa_preparation_reclaimed,
        )
        from ai_software_engineer.work_queue.verification_reservation import (
            QueuedVerificationReservation,
        )

        def inspect_preflight(task: Task, source: str) -> DeliveryPreflightReceipt | None:
            if native_registry is None:
                return None
            from ai_software_engineer.orchestration.retry import _latest

            selected_plan = _latest(accepted_artifacts.list_for_task(task.id), PlanArtifact)
            if selected_plan is None:
                raise ValueError("preflight requires the accepted Plan artifact")
            return self._inspect_native_prerequisites(
                facts,
                task,
                selected_plan,
                definitions,
                native_registry,
                source,
            )

        def guard_rejected_knowledge(task: Task, step: QueuedRoleStep, claim: QueueClaim) -> None:
            if (
                task.status is not TaskStatus.IMPLEMENTING
                or claim.work_item.role is not AgentRole.CODER
            ):
                return
            from ai_software_engineer.git import GitWorktreeManager
            from ai_software_engineer.manager.rejected_knowledge_preparation import (
                carry_rejected_knowledge,
            )

            carry_rejected_knowledge(
                task=task,
                step=step,
                claim=claim,
                records=knowledge_records,
                state=facts.workspace.directory("state"),
                queue=queue,
                artifacts=FileArtifactStore(facts.workspace.directory("artifacts"), read_only=True),
                git=GitWorktreeManager(
                    facts.workspace.repository_root,
                    Path(self._config.platform_root).expanduser().resolve()
                    / "worktrees"
                    / dispatch.repository_id,
                    branch_names={dispatch.task_id: dispatch.task.branch_name},
                ),
                scope=EngineeringScope(
                    team_id=self._config.team_id,
                    project_id=facts.workspace.manifest.project_id,
                    repository_id=dispatch.repository_id,
                    repository_root=task.repository,
                ),
                requirement_id=requirement_id or task.id,
            )

        with RuntimeSession(
            runtime_config,
            environment=self._environment,
            agent_adapter=adapter,
            artifact_store=accepted_artifacts,
            interruption_control=interruption_control,
            coder_execution_inputs=baseline_inputs,
            verification_reservation=QueuedVerificationReservation(queue),
            coder_scope_floor=lambda current: task_coder_scope_floor(
                facts.workspace.directory("state"), current
            ),
            delivery_failure_control=failure_control,
            invocation_control=PreflightInvocationControl(
                delegate=invocation_control,
                guard=worker_guard,
                task_reader=current_task,
                inspect=inspect_preflight,
                records=preflight_records,
                failure_control=failure_control,
                prepare_verifier=adapter.prepare_verifier,
                observe_verifier=adapter.observe_verifier_preparation,
                resumed_preparation=queue.preparation_resume_consumed,
                reclaimed_static_preparation=lambda intent, claim: static_qa_preparation_reclaimed(
                    queue,
                    self._config.require_mysql_dsn(self._environment),
                    preflight_records,
                    invocation_control.records,
                    adapter.observe_verifier_preparation,
                    intent,
                    claim,
                    knowledge_records=knowledge_records,
                ),
                prepare_input=adapter.prepare_input,
                discard_prepared_input=adapter.discard_prepared_input,
                context_reader=contexts.get,
            ),
            agent_definitions=definitions,
            repository_root=facts.workspace.repository_root,
            context_builder=knowledge_contexts,
            human_action_recorder=EngineeringHumanActionRecorder(
                KnowledgeHumanActionRecorder(tuple(audit_stores), requirement_id=requirement_id),
                facts.workspace.directory("state") / "execution-baselines",
                recovery_input_root=facts.workspace.directory("state") / "delivery-waits",
                recovery_input_resolution_reader=queue,
            ),
            transition_gate=KnowledgeDeliveryGate(
                records=KnowledgeRecordStore(facts.workspace.root / "knowledge" / "runs"),
                artifacts=accepted_artifacts,
                contexts=contexts,
            )
            if isinstance(knowledge_contexts, KnowledgeRunContextBuilder)
            else None,
        ) as runtime:
            active_runtime = runtime
            supervisor = QueuedDeliverySupervisor(
                queue=queue,
                guard=worker_guard,
                artifacts=accepted_artifacts,
                allocation_sha256=dispatch.dispatch_sha256,
                repository_id=dispatch.repository_id,
                records=knowledge_records,
                locks_root=facts.workspace.directory("state") / "queue-worker-locks",
                build_step=approved.build_step,
                dispatcher=approved.dispatcher,
                preparation_guard=guard_rejected_knowledge,
            )
            return supervisor.run(
                runtime,
                dispatch.task_id,
                terminal_result=lambda: _terminal_delivery_result(
                    runtime.task_repository,
                    accepted_artifacts,
                    dispatch.task_id,
                    coder_execution_inputs=baseline_inputs,
                ),
                close_worktrees=adapter.close_clean_worktrees,
            )

    def _native_verifier(
        self,
        facts: _ProjectFacts,
        task: Task,
        requirement_id: str,
        *,
        inputs_reader: NativeRoleVerificationInputsReader | None = None,
    ) -> RegisteredNativePythonVerifier:
        from ai_software_engineer.manager.delivery_preflight import DeliveryPreflightScope
        from ai_software_engineer.manager.native_verification import RegisteredNativePythonVerifier

        if task.engineering_policy is None:
            raise ValueError("native verifier requires frozen engineering authority")
        return RegisteredNativePythonVerifier(
            scope=DeliveryPreflightScope(
                team_id=self._config.team_id,
                project_id=facts.workspace.manifest.project_id,
                repository_id=facts.workspace.repository_id,
                requirement_id=requirement_id,
            ),
            engineering_scope=task.engineering_policy.scope,
            repository_workspace_root=facts.workspace.root,
            codex_executable=self._config.codex_executable,
            inputs_reader=inputs_reader,
        )

    def _inspect_native_prerequisites(
        self,
        facts: _ProjectFacts,
        task: Task,
        plan: PlanArtifact,
        definitions: Mapping[AgentRole, AgentDefinition],
        registry: RegisteredNativePythonVerifier,
        source: str,
    ) -> DeliveryPreflightReceipt:
        from ai_software_engineer.artifacts import artifact_digest
        from ai_software_engineer.domain.native_verification import NativeVerificationWaiting
        from ai_software_engineer.manager.delivery_preflight import inspect_delivery_prerequisites

        discovery_failure = None
        discovery_detail = None
        try:
            discovery = registry.discover_partitioned(
                task, plan, registry.scope, source_revision=source
            )
            capabilities = discovery.capabilities
            assert plan.content.verification_requirements is not None
            prerequisites = discovery.original_prerequisites(plan.content.verification_requirements)
        except NativeVerificationWaiting as error:
            discovery_failure = error.reason
            discovery_detail = error.detail_code
            capabilities = ()
            prerequisites = ()
        if plan.content.verification_requirements is None:
            raise ValueError(
                "new engineering-policy Task requires planned verification requirements"
            )
        route_kinds: dict[AgentRole, ProviderRouteKind] = {
            role: self._config.routes_for(team_role)[0].kind.value
            for role, team_role in (
                (AgentRole.QA, TeamRole.QA),
                (AgentRole.REVIEWER, TeamRole.REVIEWER),
            )
        }
        return inspect_delivery_prerequisites(
            scope=registry.scope,
            task=task,
            plan_sha256=artifact_digest(plan),
            requirements=plan.content.verification_requirements,
            definitions=definitions,
            route_kinds=route_kinds,
            environment=self._environment,
            controlled_capabilities=capabilities,
            controlled_discovery_failure=discovery_failure,
            controlled_discovery_detail=discovery_detail,
            controlled_prerequisites=prerequisites,
            checked_at=self._clock(),
            source_revision=source,
        )

    def inspect_delivery_wait_prerequisites(
        self,
        task: Task,
        step: QueuedRoleStep,
        checkpoint: ProjectDeliveryCheckpoint,
    ) -> DeliveryPreflightReceipt:
        """Recheck current prerequisites using the same production executor registration."""
        from ai_software_engineer.manager.baseline_store import FileExecutionBaselineStore
        from ai_software_engineer.orchestration.retry import _latest
        from ai_software_engineer.work_queue.worker import (
            AcceptedArtifactStore,
            WorkerExecutionGuard,
        )

        # Investigation checks today's executor against the approved queued
        # input. A platform/main checkout upgrade must not replace that input
        # or prevent investigation before any prerequisite is inspected.
        facts = self._sealed_facts_for_checkpoint(checkpoint)
        baseline_root = facts.workspace.directory("state") / "execution-baselines" / task.id
        if baseline_root.is_dir():
            bindings = FileExecutionBaselineStore(baseline_root, read_only=True).bindings_for_task(
                task.id
            )
            if bindings:
                bindings[-1].require_task(task)
        authority = MySqlDispatchAuthority(
            self._dsn,
            request_revisions=facts.product,
            planner_records=facts.planning,
        )
        dispatch = authority.get_allocation(cast(str, checkpoint.dispatch_commit_id))
        if task.id != checkpoint.task_id or task.id != step.work_item.task_id:
            raise ValueError("prerequisite investigation belongs to another native Task")
        queue = self._role_queue
        if queue is None:
            from ai_software_engineer.manager.queue_capacity import production_role_queue

            queue = production_role_queue(self._dsn)
        artifacts = AcceptedArtifactStore(
            FileArtifactStore(_runtime_paths(facts.workspace).artifacts),
            queue,
            task.id,
            WorkerExecutionGuard(),
        )
        plan = _latest(artifacts.list_for_task(task.id), PlanArtifact)
        if plan is None:
            raise ValueError("prerequisite investigation has no accepted Plan")
        registry = self._native_verifier(facts, task, checkpoint.delivery_id)
        return self._inspect_native_prerequisites(
            facts,
            task,
            plan,
            _agent_definitions(
                dispatch,
                _task_commands(facts.profile),
                state_root=facts.workspace.directory("state"),
            ),
            registry,
            step.boundary.source_revision,
        )

    def _learning_team_opener(self) -> Callable[[], TeamWorkspace]:
        """Lazy, read-only reopen of this Host's Team for automatic Learning collection."""
        manifest = self._organization.manifest

        def open_team() -> TeamWorkspace:
            from ai_software_engineer.team_workspace import TeamWorkspace

            return TeamWorkspace.initialize(
                manifest.platform_root,
                team_id=manifest.team_id,
                name=manifest.name,
                read_only=True,
            )

        return open_team

    def _facts(self, preparation: PrepareProjectResult) -> _ProjectFacts:
        if preparation.status is not PrepareProjectStatus.PREPARED:
            raise ValueError("project is not prepared")
        prepared = preparation.preparation
        assert prepared is not None
        workspace = self._registry.register(
            prepared.repository_root,
            repository_id=prepared.repository_id,
        )
        profile = load_repository_profile(workspace.root, prepared.repository_profile_sha256)
        if profile.repository_id != prepared.repository_id:
            raise ValueError("prepared profile belongs to another project")
        # A legacy Git-worktree profile may retain ``unknown`` because its
        # external gitdir was intentionally not read.  A frozen source
        # revision supplied by the validated checkpoint/Task is still the
        # authoritative binding; any concrete conflicting profile revision is
        # rejected.
        if self._frozen_source_revision is not None and profile.source_revision not in {
            self._frozen_source_revision,
            "unknown",
        }:
            raise ValueError("frozen preparation does not match the Requirement source revision")
        compilation = self._baseline_store.get(workspace, preparation.baseline_compilation_sha256)
        baseline = compilation.compiled_spec
        if baseline is None:
            raise ValueError("prepared baseline is missing")
        state = workspace.directory("state")
        return _ProjectFacts(
            preparation=preparation,
            workspace=workspace,
            profile=profile,
            baseline=baseline,
            product=FileProductRecordStore(state / "product"),
            design=FileDesignRecordStore(state / "design"),
            planning=FileExecutionPlanStore(state / "planning"),
        )

    def _read_sealed_preparation(
        self, checkpoint: ProjectDeliveryCheckpoint
    ) -> PrepareProjectResult:
        """Reopen original approved records; target/runtime upgrade is a separate operation."""
        from ai_software_engineer.manager.sealed_preparation import load_sealed_preparation

        checkpoint.validate_integrity()
        if checkpoint.preparation_sha256 is None:
            raise ValueError("需求缺少原始已批准准备记录")
        repository_root = Path(checkpoint.repository_root)
        workspace_root = self._registry.registry_root / checkpoint.repository_id
        if any(path.is_symlink() for path in (workspace_root, *workspace_root.parents)):
            raise ValueError("原始需求工作空间路径不安全")
        # This is a read-only reopen, not register/prepare/discover. Missing
        # sidecars cannot be recreated to manufacture an old approved context.
        workspace = self._registry._open_existing(
            checkpoint.repository_id,
            repository_root,
            workspace_root,
        )
        return load_sealed_preparation(
            workspace, checkpoint.preparation_sha256, organization=self._organization
        )

    def _sealed_facts_for_checkpoint(self, checkpoint: ProjectDeliveryCheckpoint) -> _ProjectFacts:
        return self._facts(self._read_sealed_preparation(checkpoint))

    def _facts_for_checkpoint(self, checkpoint: ProjectDeliveryCheckpoint) -> _ProjectFacts:
        if checkpoint.task_id is not None:
            from ai_software_engineer.manager.baseline_store import FileExecutionBaselineStore

            workspace = self._registry.register(
                checkpoint.repository_root,
                repository_id=checkpoint.repository_id,
            )
            baseline_root = (
                workspace.directory("state") / "execution-baselines" / checkpoint.task_id
            )
            if baseline_root.is_dir():
                bindings = FileExecutionBaselineStore(
                    baseline_root, read_only=True
                ).bindings_for_task(
                    checkpoint.task_id,
                )
                if bindings:
                    with closing(MySqlTaskRepository(self._dsn)) as repository:
                        bindings[-1].require_task(repository.get(checkpoint.task_id))
                    return self._sealed_facts_for_checkpoint(checkpoint)
        try:
            preparation = self.prepare(checkpoint.repository_root)
        except ProjectPreparationDrift as error:
            raise _PreparationCheckpointDrift(
                checkpoint.preparation_sha256 or "未知", None
            ) from error
        if (
            preparation.preparation is None
            or preparation.repository_id != checkpoint.repository_id
            or preparation.preparation.preparation_sha256 != checkpoint.preparation_sha256
        ):
            raise _PreparationCheckpointDrift(
                checkpoint.preparation_sha256 or "未知",
                preparation.preparation.preparation_sha256
                if preparation.preparation is not None
                else None,
            )
        return self._facts(preparation)

    @contextmanager
    def rejected_knowledge_retry_scope(
        self, checkpoint: ProjectDeliveryCheckpoint
    ) -> Iterator[RejectedKnowledgePreparationEvidence | None]:
        """Revalidate one expired legacy no-main refusal while holding its Task flock."""
        from ai_software_engineer.domain.task import task_matches_dispatch
        from ai_software_engineer.git import GitWorktreeManager
        from ai_software_engineer.knowledge.store import KnowledgeRecordStore
        from ai_software_engineer.manager.queue_capacity import production_role_queue
        from ai_software_engineer.manager.rejected_knowledge_preparation import (
            rejected_assessment_for_work,
            rejected_knowledge_evidence,
        )
        from ai_software_engineer.work_queue.worker import WorkerExecutionGuard

        if (
            checkpoint.stage not in {DeliveryStage.BLOCKED, DeliveryStage.FAILED}
            or checkpoint.failed_stage is not DeliveryStage.DELIVERING
            or checkpoint.failure_code is not DeliveryFailureCode.INVARIANT_VIOLATION
            or checkpoint.task_id is None
            or checkpoint.task_status is not TaskStatus.IMPLEMENTING
            or checkpoint.task_revision is None
            or checkpoint.candidate_revision is not None
            or checkpoint.dispatch_commit_id is None
        ):
            yield None
            return
        facts = self._sealed_facts_for_checkpoint(checkpoint)
        authority = MySqlDispatchAuthority(
            self._dsn, request_revisions=facts.product, planner_records=facts.planning
        )
        allocation = authority.get_allocation(checkpoint.dispatch_commit_id)
        queue = self._role_queue or production_role_queue(self._dsn)
        state = facts.workspace.directory("state")
        guard = WorkerExecutionGuard()
        scope = EngineeringScope(
            team_id=self._config.team_id,
            project_id=facts.workspace.manifest.project_id,
            repository_id=allocation.repository_id,
            repository_root=checkpoint.repository_root,
        )
        with (
            guard.task_scope(state / "queue-worker-locks", checkpoint.task_id),
            closing(MySqlTaskRepository(self._dsn)) as repository,
        ):
            task = repository.get(checkpoint.task_id)
            items = queue.items_for_task(task.id)
            pending = tuple(item for item in items if item.status is not WorkItemStatus.CLOSED)
            if len(pending) != 1 or pending[0].status is not WorkItemStatus.RUNNING:
                yield None
                return
            (item,) = pending
            requirement_id = self._knowledge_requirement_for_allocation(
                checkpoint,
                facts=facts,
                authority=authority,
                dispatch=allocation,
                task=task,
            )
            observation = rejected_assessment_for_work(
                records_root=facts.workspace.root / "knowledge" / "runs",
                task=task,
                item=item,
                scope=scope,
                requirement_id=requirement_id,
            )
            if observation is None:
                yield None
                return
            from ai_software_engineer.knowledge.legacy_scope import (
                require_delivery_requirement_scope,
            )

            require_delivery_requirement_scope(
                observation.binding,
                requirement_id,
                records=KnowledgeRecordStore(
                    facts.workspace.root / "knowledge" / "runs", read_only=True
                ),
            )
            if task.work_budget_exhausted or task.attempts >= task.max_attempts:
                raise ValueError("知识拒绝接续的冻结工作额度已耗尽, 原现场保留")
            if (
                allocation.task_id != task.id
                or allocation.repository_id != checkpoint.repository_id
                or allocation.dispatch_sha256 != checkpoint.dispatch_commit_sha256
                or not task_matches_dispatch(task, allocation.task)
                or task.repository != checkpoint.repository_root
                or task.repository != str(facts.workspace.repository_root)
                or task.metadata.get("repository_id") != checkpoint.repository_id
                or task.status is not TaskStatus.IMPLEMENTING
                or repository.current_revision(task.id) != checkpoint.task_revision
            ):
                raise ValueError("知识拒绝与当前需求、任务或分配已不一致, 原现场保留")
            admission = queue.admission(task.id)
            step = queue.step(item.id)
            claims = queue.claims_for_work_item(item.id)
            if (
                admission is None
                or admission.allocation_sha256 != allocation.dispatch_sha256
                or admission.repository_id != allocation.repository_id
                or item.role is not AgentRole.CODER
                or item.attempt != task.attempts
                or item.checkpoint_sequence != checkpoint.task_revision
                or step.allocation_sha256 != allocation.dispatch_sha256
                or not claims
                or len(claims) > 512
            ):
                raise ValueError("知识拒绝缺少唯一原队列和领取事实, 原现场保留")
            current_claim = max(claims, key=lambda value: value.work_item.dispatch_sequence)
            active = tuple(
                lease
                for lease in queue.list_active_leases(now=datetime.min.replace(tzinfo=UTC))
                if lease.task_id == task.id
            )
            if (
                len(active) != 1
                or active[0].id != current_claim.lease.id
                or active[0].expires_at > datetime.now(UTC)
                or any(
                    known.id != item.id
                    and (
                        (known.checkpoint_sequence, known.attempt)
                        >= (item.checkpoint_sequence, item.attempt)
                        or known.parent_work_item_id == item.id
                    )
                    for known in items
                )
            ):
                raise ValueError("知识拒绝仍有有效领取或后继所有者, 原现场保留")
            git = GitWorktreeManager(
                facts.workspace.repository_root,
                Path(self._config.platform_root).expanduser().resolve()
                / "worktrees"
                / allocation.repository_id,
                branch_names={task.id: task.branch_name},
            )

            def read_proof() -> RejectedKnowledgePreparationEvidence:
                return rejected_knowledge_evidence(
                    observation=observation,
                    task=task,
                    item=item,
                    step=step,
                    scope=scope,
                    state=state,
                    route_root=model_route_root(facts.workspace.root),
                    queue=queue,
                    artifacts=FileArtifactStore(
                        facts.workspace.directory("artifacts"), read_only=True
                    ),
                    git=git,
                    current_claim=current_claim,
                    require_carry=len(claims) > 1,
                )

            proof = read_proof()
            if (
                repository.get(task.id) != task
                or repository.current_revision(task.id) != checkpoint.task_revision
                or queue.items_for_task(task.id) != items
                or queue.step(item.id) != step
                or queue.claims_for_work_item(item.id) != claims
                or read_proof() != proof
                or tuple(
                    lease
                    for lease in queue.list_active_leases(now=datetime.min.replace(tzinfo=UTC))
                    if lease.task_id == task.id
                )
                != active
            ):
                raise ValueError("知识拒绝调查期间事实已变化, 原现场保留")
            yield proof

    @contextmanager
    def rejected_candidate_reentry_scope(
        self, checkpoint: ProjectDeliveryCheckpoint
    ) -> Iterator[RejectedCandidateReentryProof | None]:
        """Hold real Task/queue fences through one released rescue cursor append."""
        from ai_software_engineer.domain.execution_baseline import BaselinePurpose
        from ai_software_engineer.domain.task import task_matches_dispatch
        from ai_software_engineer.git import GitWorktreeManager
        from ai_software_engineer.git.mutation import capture_mutation_inventory
        from ai_software_engineer.manager.baseline_models import BaselineContinueAuthorization
        from ai_software_engineer.manager.baseline_store import FileExecutionBaselineStore
        from ai_software_engineer.manager.queue_capacity import production_role_queue
        from ai_software_engineer.work_queue.baseline import BaselineQueueRelease
        from ai_software_engineer.work_queue.worker import WorkerExecutionGuard

        if (
            checkpoint.stage not in {DeliveryStage.BLOCKED, DeliveryStage.FAILED}
            or checkpoint.failed_stage is not DeliveryStage.DELIVERING
            or checkpoint.failure_code is not DeliveryFailureCode.INVARIANT_VIOLATION
            or checkpoint.task_id is None
            or checkpoint.task_status is not TaskStatus.IMPLEMENTING
            or checkpoint.task_revision is None
            or checkpoint.candidate_revision is not None
            or checkpoint.dispatch_commit_id is None
        ):
            yield None
            return
        facts = self._sealed_facts_for_checkpoint(checkpoint)
        state = facts.workspace.directory("state")
        root = state / "execution-baselines" / checkpoint.task_id
        if not root.is_dir():
            yield None
            return
        store = FileExecutionBaselineStore(root, read_only=True)
        # Do this cheap, read-only discriminator before taking the queue idle
        # fence.  A normal stopped-execution/knowledge retry may share the
        # same checkpoint shape, but it must keep its existing recovery route;
        # entering the idle scope first would turn that normal route into a
        # spurious rescue error when its latest baseline has another purpose.
        initial_bindings = store.bindings_for_task(checkpoint.task_id)
        if (
            not initial_bindings
            or initial_bindings[-1].purpose is not BaselinePurpose.REJECTED_CANDIDATE_RESCUE
        ):
            yield None
            return
        queue = self._role_queue or production_role_queue(self._dsn)
        authority = MySqlDispatchAuthority(
            self._dsn, request_revisions=facts.product, planner_records=facts.planning
        )
        allocation = authority.get_allocation(checkpoint.dispatch_commit_id)
        guard = WorkerExecutionGuard()
        with (
            guard.task_scope(state / "queue-worker-locks", checkpoint.task_id),
            queue.idle_task_scope(checkpoint.task_id) as cursor,
            closing(MySqlTaskRepository(self._dsn)) as repository,
        ):
            bindings = store.bindings_for_task(checkpoint.task_id)
            if (
                not bindings
                or bindings[-1].purpose is not BaselinePurpose.REJECTED_CANDIDATE_RESCUE
            ):
                yield None
                return
            binding = bindings[-1]
            continuation = store.records.find(
                "baseline-continuations", binding.binding_sha256, BaselineContinueAuthorization
            )
            task = repository.get(checkpoint.task_id)
            plan = store.plan(binding.plan_sha256)
            pending = tuple(
                item
                for item in queue.items_for_task(task.id)
                if item.status is not WorkItemStatus.CLOSED
            )
            if len(pending) != 1:
                raise ValueError("候选恢复缺少唯一保留后继工作项")
            (ready,) = pending
            release = None
            if ready.status is WorkItemStatus.READY:
                if continuation is None or not queue.pending_baseline_release(
                    binding, continuation, cursor=cursor
                ):
                    raise ValueError("候选恢复READY后继缺少已提交的精确继续决定")
                release = BaselineQueueRelease(
                    task_id=task.id,
                    binding=binding,
                    authorization=continuation,
                    ready_work_item=ready,
                )
            proof = RejectedCandidateReentryProof(
                checkpoint_sha256=checkpoint.checkpoint_sha256,
                plan=plan,
                binding=binding,
                work_item=ready,
                release=release,
                task=task,
                task_revision=repository.current_revision(task.id),
            )
            proof.require_for(checkpoint)
            admission = queue.admission(task.id)
            step = queue.step(ready.id)
            rejected = plan.facts.rejected_candidate_output
            assert rejected is not None
            if (
                allocation.task_id != task.id
                or allocation.repository_id != checkpoint.repository_id
                or allocation.dispatch_sha256 != checkpoint.dispatch_commit_sha256
                or not task_matches_dispatch(task, allocation.task)
                or binding.scope.team_id != self._config.team_id
                or binding.scope.project_id != facts.workspace.manifest.project_id
                or task.repository != str(facts.workspace.repository_root)
                or task.metadata.get("repository_id") != checkpoint.repository_id
                or admission is None
                or admission.allocation_sha256 != allocation.dispatch_sha256
                or admission.repository_id != checkpoint.repository_id
                or pending != (ready,)
                or step.allocation_sha256 != allocation.dispatch_sha256
                or step.boundary.source_revision != binding.execution_source_revision
                or queue.claims_for_work_item(ready.id)
                or queue.get(rejected.work_item_id).status is not WorkItemStatus.CLOSED
                or any(
                    isinstance(artifact, ImplementationReportArtifact)
                    for artifact in FileArtifactStore(
                        facts.workspace.directory("artifacts"), read_only=True
                    ).list_for_task(task.id)
                )
            ):
                raise ValueError("已释放候选恢复缺少精确原分配或未领取的唯一后继")
            manager = GitWorktreeManager(
                facts.workspace.repository_root,
                Path(self._config.platform_root).expanduser().resolve()
                / "worktrees"
                / allocation.repository_id,
                branch_names={task.id: task.branch_name},
            )
            manager.verify_mutations(
                plan.dirty_capture.to_capture(),
                plan.facts.permissions,
                denied_paths=plan.facts.denied_paths,
            )
            manager.verify_mutations(
                plan.complete_capture.to_capture(),
                plan.facts.permissions,
                denied_paths=plan.facts.denied_paths,
            )
            if (
                capture_mutation_inventory(Path(binding.worktree_path)).sha256
                != binding.after_inventory_sha256
                or repository.get(task.id) != task
                or repository.current_revision(task.id) != proof.task_revision
                or store.bindings_for_task(task.id) != bindings
                or queue.get(ready.id) != ready
                or (
                    release is not None
                    and (
                        continuation is None
                        or not queue.pending_baseline_release(binding, continuation, cursor=cursor)
                    )
                )
            ):
                raise ValueError("候选恢复重新进入交付前现场或精确继续事实已变化")
            yield proof

    @contextmanager
    def stopped_execution_retry_scope(
        self, checkpoint: ProjectDeliveryCheckpoint
    ) -> Iterator[StoppedCoderExecutionProof | None]:
        """Only re-enter an exact stopped unknown Coder while its Task lock is held.

        No idle SQL fence or queue mutation belongs here: the existing Dispatcher
        expires/reclaims the old claim after this scope has released the flock.
        """
        from ai_software_engineer.domain.task import task_matches_dispatch
        from ai_software_engineer.manager.queue_capacity import production_role_queue
        from ai_software_engineer.orchestration.continuation_models import ContinuationScope
        from ai_software_engineer.work_queue.worker import WorkerExecutionGuard

        if (
            checkpoint.stage not in {DeliveryStage.BLOCKED, DeliveryStage.FAILED}
            or checkpoint.failed_stage is not DeliveryStage.DELIVERING
            or checkpoint.failure_code is not DeliveryFailureCode.INVARIANT_VIOLATION
            or checkpoint.task_id is None
            or checkpoint.task_status is not TaskStatus.IMPLEMENTING
            or checkpoint.task_revision is None
            or checkpoint.candidate_revision is not None
            or checkpoint.dispatch_commit_id is None
        ):
            yield None
            return
        facts = self._sealed_facts_for_checkpoint(checkpoint)
        authority = MySqlDispatchAuthority(
            self._dsn, request_revisions=facts.product, planner_records=facts.planning
        )
        allocation = authority.get_allocation(checkpoint.dispatch_commit_id)
        queue = self._role_queue or production_role_queue(self._dsn)
        state = facts.workspace.directory("state")
        guard = WorkerExecutionGuard()
        permissions = _agent_definitions(
            allocation, _task_commands(facts.profile), state_root=state
        )[AgentRole.CODER].permissions
        expected_scope = ContinuationScope(
            team_id=self._config.team_id,
            project_id=facts.workspace.manifest.project_id,
            repository_id=allocation.repository_id,
            requirement_id=checkpoint.delivery_id,
            dispatch_sha256=allocation.dispatch_sha256,
        )
        with (
            guard.task_scope(state / "queue-worker-locks", checkpoint.task_id),
            closing(MySqlTaskRepository(self._dsn)) as repository,
        ):
            task = repository.get(checkpoint.task_id)
            if (
                allocation.task_id != task.id
                or allocation.repository_id != checkpoint.repository_id
                or allocation.dispatch_sha256 != checkpoint.dispatch_commit_sha256
                or not task_matches_dispatch(task, allocation.task)
                or task.repository != checkpoint.repository_root
                or task.repository != str(facts.workspace.repository_root)
                or task.metadata.get("repository_id") != checkpoint.repository_id
                or task.status is not TaskStatus.IMPLEMENTING
                or repository.current_revision(task.id) != checkpoint.task_revision
            ):
                raise ValueError("原停止执行与当前需求、任务或分配已不一致, 原现场保留")
            admission = queue.admission(task.id)
            items = queue.items_for_task(task.id)
            pending = tuple(item for item in items if item.status is not WorkItemStatus.CLOSED)
            if (
                admission is None
                or admission.allocation_sha256 != allocation.dispatch_sha256
                or admission.repository_id != allocation.repository_id
                or len(pending) != 1
            ):
                raise ValueError("原停止执行缺少唯一原队列接纳事实, 原现场保留")
            (item,) = pending
            step = queue.step(item.id)
            claims = queue.claims_for_work_item(item.id)
            if (
                item.status is not WorkItemStatus.RUNNING
                or item.role is not AgentRole.CODER
                or item.attempt != task.attempts
                or item.checkpoint_sequence != checkpoint.task_revision
                or step.allocation_sha256 != allocation.dispatch_sha256
                or len(claims) != 1
            ):
                raise ValueError("原停止执行已有后继领取或队列边界变化, 原现场保留")
            (original,) = claims
            # Read ACTIVE rows including expired rows. An expired lease is not
            # stop proof; current original-session emptiness is checked below.
            active = tuple(
                lease
                for lease in queue.list_active_leases(now=datetime.min.replace(tzinfo=UTC))
                if lease.task_id == task.id
            )
            if (
                len(active) != 1
                or active[0].id != original.lease.id
                or active[0].expires_at > datetime.now(UTC)
                or any(
                    known.id != item.id
                    and (
                        (known.checkpoint_sequence, known.attempt)
                        >= (item.checkpoint_sequence, item.attempt)
                        or known.parent_work_item_id == item.id
                    )
                    for known in items
                )
            ):
                raise ValueError("原停止执行仍有有效领取或后继所有者, 原现场保留")

            def read_proof() -> StoppedCoderExecutionProof | None:
                return read_stopped_coder_execution(
                    task,
                    item,
                    step,
                    expected_scope=expected_scope,
                    state=state,
                    route_root=model_route_root(facts.workspace.root),
                    repository=repository,
                    queue=queue,
                    artifacts=FileArtifactStore(
                        facts.workspace.directory("artifacts"), read_only=True
                    ),
                    permissions=permissions,
                    task_lock=guard,
                )

            proof = read_proof()
            if proof is not None and proof.invocation_start.lease_id != original.lease.id:
                raise ValueError("停止证明未绑定唯一原领取, 原现场保留")
            if (
                repository.get(task.id) != task
                or repository.current_revision(task.id) != checkpoint.task_revision
                or queue.items_for_task(task.id) != items
                or queue.step(item.id) != step
                or queue.claims_for_work_item(item.id) != claims
                or read_proof() != proof
                or tuple(
                    lease
                    for lease in queue.list_active_leases(now=datetime.min.replace(tzinfo=UTC))
                    if lease.task_id == task.id
                )
                != active
            ):
                raise ValueError("原停止执行调查期间事实已变化, 原现场保留")
            # The entry service appends its fresh checkpoint inside this scope,
            # then exits before normal Worker acquisition of this same flock.
            yield proof

    def _knowledge_requirement_for_allocation(
        self,
        checkpoint: ProjectDeliveryCheckpoint,
        *,
        facts: _ProjectFacts,
        authority: MySqlDispatchAuthority,
        dispatch: DeliveryAllocation,
        task: Task,
        knowledge_context_sources: tuple[ContextSource, ...] = (),
    ) -> str:
        """Derive the exact approved joint scope from the sealed allocation lineage."""
        sources = (*self._delivery_context_sources, *knowledge_context_sources)
        parent_ids = {
            source.uri.split("/")[2] for source in sources if source.uri.startswith("joint://")
        }
        if isinstance(dispatch, RecoveryDispatchRecord):
            from ai_software_engineer.manager.baseline_knowledge_scope import (
                recovery_knowledge_requirement_id,
            )
            from ai_software_engineer.recovery.entry import open_recovery_plan

            recovery_root = facts.workspace.root / "state" / f"recovery-{checkpoint.delivery_id}"
            recovery_store, recovery_plan = open_recovery_plan(
                self._config, recovery_root / f"plan-{dispatch.recovery_plan_sha256}.json"
            )
            sealed = recovery_store.get_task_record(recovery_plan.plan_sha256)
            if (
                sealed.task != dispatch.task
                or sealed.record_sha256 != dispatch.recovery_task_record_sha256
            ):
                raise ValueError("基线调查的恢复任务与精确原计划不同")
            retained_parent = recovery_knowledge_requirement_id(
                self._config, recovery_plan, checkpoint, load_allocation=authority.get_allocation
            )
            if retained_parent is not None:
                parent_ids.add(retained_parent)
        if len(parent_ids) > 1:
            raise ValueError("基线调查的获批父需求知识作用域不唯一")
        return next(iter(parent_ids), task.id)

    def execution_baseline_service(
        self,
        checkpoint: ProjectDeliveryCheckpoint,
        *,
        repository: MySqlTaskRepository,
        project_id: str,
        purpose: BaselinePurpose = BaselinePurpose.SOURCE_REBIND,
        plan_sha256: str | None = None,
        knowledge_context_sources: tuple[ContextSource, ...] = (),
    ) -> ExecutionBaselineService:
        """Compose exact same-Task source recovery from frozen approved inputs."""
        from ai_software_engineer.domain.engineering_authority import EngineeringScope
        from ai_software_engineer.git import GitWorktreeManager
        from ai_software_engineer.git.baseline import GitExecutionBaselineAdapter
        from ai_software_engineer.manager.baseline_production import ProductionBaselineFactCollector
        from ai_software_engineer.manager.baseline_store import FileExecutionBaselineStore
        from ai_software_engineer.manager.execution_baseline import (
            ExecutionBaselineService,
            StoredCoderExecutionInputResolver,
        )
        from ai_software_engineer.manager.queue_capacity import production_role_queue

        facts = self._sealed_facts_for_checkpoint(checkpoint)
        if checkpoint.task_id is None or checkpoint.dispatch_commit_id is None:
            raise ValueError("需求尚无已批准的交付任务, 不能更新执行基线")
        authority = MySqlDispatchAuthority(
            self._dsn,
            request_revisions=facts.product,
            planner_records=facts.planning,
        )
        dispatch = authority.get_allocation(checkpoint.dispatch_commit_id)
        task = repository.get(checkpoint.task_id)
        if dispatch.task_id != task.id or facts.workspace.manifest.project_id != project_id:
            raise ValueError("执行基线未绑定当前 Project 的原批准交付任务")
        knowledge_requirement_id = self._knowledge_requirement_for_allocation(
            checkpoint,
            facts=facts,
            authority=authority,
            dispatch=dispatch,
            task=task,
            knowledge_context_sources=knowledge_context_sources,
        )
        store = FileExecutionBaselineStore(
            facts.workspace.directory("state") / "execution-baselines" / task.id,
        )
        if plan_sha256 is not None:
            purpose = store.plan(plan_sha256).purpose
        queue = self._role_queue or production_role_queue(self._dsn)
        manager = GitWorktreeManager(
            facts.workspace.repository_root,
            Path(self._config.platform_root).expanduser().resolve()
            / "worktrees"
            / dispatch.repository_id,
            branch_names={task.id: task.branch_name},
        )
        from ai_software_engineer.manager.owned_session_boot_bridge import ScopedNativeStopVerifier

        boot_scope = EngineeringScope(
            team_id=self._config.team_id,
            project_id=project_id,
            repository_id=dispatch.repository_id,
            repository_root=str(facts.workspace.repository_root),
        )
        collector = ProductionBaselineFactCollector(
            open_team=self._learning_team_opener(),
            automatic_learning_collection=(
                self._config.execution_retry_policy.automatic_learning_collection
            ),
            native_stop_verifier=ScopedNativeStopVerifier(
                state=facts.workspace.directory("state"),
                task=task,
                scope=boot_scope,
                requirement_id=checkpoint.delivery_id,
                knowledge_requirement_id=knowledge_requirement_id,
                repository=repository,
            ),
            purpose=purpose,
            route_root=model_route_root(facts.workspace.root),
            allocation=dispatch,
            scope=EngineeringScope(
                team_id=self._config.team_id,
                project_id=project_id,
                repository_id=dispatch.repository_id,
                repository_root=str(facts.workspace.repository_root),
            ),
            requirement_id=checkpoint.delivery_id,
            knowledge_requirement_id=knowledge_requirement_id,
            repository=repository,
            queue=queue,
            artifacts=FileArtifactStore(facts.workspace.directory("artifacts"), read_only=True),
            git=manager,
            sidecar_state=facts.workspace.directory("state"),
            locks_root=facts.workspace.directory("state") / "queue-worker-locks",
            permissions=_agent_definitions(
                dispatch,
                _task_commands(facts.profile),
                state_root=facts.workspace.directory("state"),
            )[AgentRole.CODER].permissions,
            source_native_rules=facts.profile.native_rules,
            structured_project_rules=facts.baseline.rules,
            runtime_manifest_sha256=digest(self._config.to_wire()),
            inputs=StoredCoderExecutionInputResolver(store),
        )
        return ExecutionBaselineService(
            store=store,
            git=GitExecutionBaselineAdapter(manager),
            facts=collector,
            publish_completion=collector.publish_completion,
            publish_continuation=collector.publish_continuation,
        )

    def _product_service(self, facts: _ProjectFacts) -> ProductDiscoveryService:
        preparation = facts.preparation.preparation
        assert preparation is not None
        return ProductDiscoveryService(
            preparation=preparation,
            repository_profile=facts.profile,
            project_baseline=facts.baseline,
            store=facts.product,
            adapter=StructuredProductAgentAdapter(
                self._structured_clients.for_project(
                    facts.workspace.repository_root,
                    TeamRole.PRODUCT,
                ),
                trusted_legacy_projection=self._trusted_legacy_product_projection,
            ),
            stage_advancer=self._stage_advancer,
            human_decision_verifier=self._human_decision_verifier,
        )

    @staticmethod
    def _product_authorization(
        facts: _ProjectFacts,
        delivery_id: str,
    ) -> StageAdvanceAuthorization:
        operation = facts.product.find_operation(_approval_operation_id(delivery_id))
        if operation is None:
            raise ValueError("Product approval operation is missing")
        payload = operation.result_payload.get("authorization")
        if not isinstance(payload, dict):
            raise ValueError("Product approval authorization is missing")
        authorization = StageAdvanceAuthorization.model_validate(payload)
        authorization.validate_integrity()
        return authorization

    def _workforce(
        self,
    ) -> tuple[tuple[AgentProfile, ...], ModelPolicy]:
        return production_team_roster(self._config)

    @staticmethod
    def _guard(label: str, operation: Callable[[], ResultT]) -> ResultT:
        from ai_software_engineer.knowledge.diagnostics import knowledge_error_code
        from ai_software_engineer.knowledge.gaps import KnowledgeGapRaised
        from ai_software_engineer.knowledge.models import KnowledgeError

        try:
            return operation()
        except (KnowledgeGapRaised, DeliveryQueuePending):
            # Requirement coordination owns the recoverable knowledge wait.
            # Keep the Task at its last checkpoint; a gap is not a role verdict.
            raise
        except DeliveryBackendFailure:
            raise
        except _PreparationCheckpointDrift as error:
            raise DeliveryBackendFailure(
                DeliveryFailureCode.CHECKPOINT_DRIFT,
                str(error),
            ) from error
        except ProjectPreparationDrift as error:
            raise DeliveryBackendFailure(
                DeliveryFailureCode.CHECKPOINT_DRIFT,
                "交付绑定的项目准备事实已漂移。平台不会自动 rebase 或覆盖历史事实；"  # noqa: RUF001
                "请基于当前代码基线重新准备，并生成精确的恢复或候选验证计划。",  # noqa: RUF001
            ) from error
        except KnowledgeError as error:
            raise DeliveryBackendFailure(
                DeliveryFailureCode.INVARIANT_VIOLATION,
                f"{label} knowledge coordination stopped safely ({knowledge_error_code(error)})",
            ) from error
        except ProductionConfigError as error:
            raise DeliveryBackendFailure(
                DeliveryFailureCode.PERMISSION_DENIED,
                f"{label} is not configured for live execution",
            ) from error
        except DispatchRejected as error:
            raise DeliveryBackendFailure(
                DeliveryFailureCode.RESOURCE_UNAVAILABLE,
                f"{label} has no eligible organization resource",
            ) from error
        except DispatchStoreUnavailable as error:
            raise DeliveryBackendFailure(
                DeliveryFailureCode.RESOURCE_UNAVAILABLE,
                f"{label} is temporarily unavailable" + _mysql_code_suffix(error),
            ) from error
        except DispatchError as error:
            raise DeliveryBackendFailure(
                DeliveryFailureCode.CHECKPOINT_DRIFT,
                f"{label} rejected stale or inconsistent facts: {error}",
            ) from error
        except DesignerOutputRejected as error:
            # Only stable application-owned reasons are safe to expose. Never
            # echo arbitrary adapter/provider text through a validation error.
            reason = {
                "successful Designer result has no TechnicalDesign": "成功输出缺少技术设计。",
                "TechnicalDesign lineage or requirement/acceptance coverage is invalid": (
                    "技术设计的来源链、需求或验收条件覆盖不正确。"
                ),
                "TechnicalDesign affected paths must be canonical repository-relative paths": (
                    "技术设计的文件路径必须是规范的仓库相对路径。"
                ),
                "v0.1 Designer supports one immutable design version": (
                    "当前版本仅支持一个不可变的原生技术设计版本。"
                ),
                "failed Designer result has no typed error": "失败输出缺少结构化错误。",
                "Designer adapter returned invalid output": "技术设计输出不符合产物契约。",
                "Designer result identity does not match request": "技术设计输出身份与请求不匹配。",
            }.get(str(error), "技术设计输出未通过契约校验，请检查设计及失败记录。")  # noqa: RUF001
            raise DeliveryBackendFailure(
                DeliveryFailureCode.INVARIANT_VIOLATION,
                f"技术设计已安全停止（DesignerOutputRejected）：{reason}",  # noqa: RUF001
            ) from error
        except Exception as error:
            from ai_software_engineer.work_queue.worker import _log_uncertain_chain

            # The stage view shows only the type; keep the exact refusing check
            # (message and frames, no payloads) in the service log for engineers.
            _log_uncertain_chain(f"{label} stage", error)
            raise DeliveryBackendFailure(
                DeliveryFailureCode.INVARIANT_VIOLATION,
                f"{label} stopped safely ({type(error).__name__})",
            ) from error


def _terminal_delivery_result(
    repository: TaskRepository,
    artifacts: ArtifactStore,
    task_id: str,
    *,
    coder_execution_inputs: CoderExecutionInputResolver | None = None,
) -> RetryResult | None:
    """Rebuild a sealed runtime result after Task completion beat checkpointing.

    The Task event stream remains authoritative.  This seam performs no model call and
    lets the Delivery journal adopt a result that was already durably completed by an
    earlier process.
    """
    task = repository.get(task_id)
    if task.status not in {TaskStatus.DONE, TaskStatus.BLOCKED, TaskStatus.FAILED}:
        return None
    events = repository.list_events(task.id)
    revision = repository.current_revision(task.id)
    if (
        not events
        or revision != len(events)
        or events[-1].to_status is not task.status
        or repository.get(task.id) != task
    ):
        raise ValueError("terminal Task event stream is inconsistent")
    event_ids = tuple(event.event_id for event in events)
    if task.status is not TaskStatus.DONE:
        from ai_software_engineer.artifacts.ordering import latest_accepted_artifact

        accepted = artifacts.list_for_task(task.id)
        if any(artifact.task_id != task.id for artifact in accepted):
            raise ValueError("terminal accepted artifact history belongs to another Task")
        source = (
            coder_execution_inputs.current(task, implementation=None, progress=None)
            if coder_execution_inputs is not None
            else None
        )
        retained_implementation = latest_accepted_artifact(
            accepted,
            ImplementationReportArtifact,
            excluded_artifact_ids=source.superseded_artifact_ids
            if source is not None
            else frozenset(),
        )
        retained_candidate = None
        if retained_implementation is not None:
            if (
                retained_implementation.source_revision
                != retained_implementation.content.commit_sha
                or {
                    mapping.criterion_id
                    for mapping in retained_implementation.content.acceptance_mapping
                }
                != {criterion.id for criterion in task.acceptance_criteria}
            ):
                raise ValueError(
                    "terminal retained candidate has invalid source or acceptance coverage"
                )
            retained_candidate = retained_implementation.content.commit_sha
        classification, reason = _terminal_failure_reason(events[-1].reason)
        artifact_ids = tuple(
            dict.fromkeys(
                (
                    *(artifact_id for event in events for artifact_id in event.artifact_ids),
                    *(artifact.artifact_id for artifact in accepted),
                )
            )
        )
        return BlockedResult(
            task=task,
            classification=classification,
            reason=reason,
            attempt=max(task.attempts, 1),
            artifact_ids=artifact_ids,
            event_ids=event_ids,
            candidate_revision=retained_candidate,
        )
    candidate = next(
        (
            event.source_revision
            for event in reversed(events)
            if event.reason in {"candidate_ready", "candidate_recovered"}
            and event.source_revision != task.base_ref
        ),
        None,
    )
    if events[-1].reason != "review_approved" or len(events[-1].artifact_ids) != 4:
        raise ValueError("DONE Task has no complete review_approved artifact set")
    result_artifacts: tuple[Artifact, ...] = tuple(
        artifacts.get(artifact_id) for artifact_id in events[-1].artifact_ids
    )
    plan, implementation, qa, review = result_artifacts
    if (
        not isinstance(plan, PlanArtifact)
        or not isinstance(implementation, ImplementationReportArtifact)
        or not isinstance(qa, QaReportArtifact)
        or not isinstance(review, ReviewReportArtifact)
        or any(artifact.task_id != task.id for artifact in result_artifacts)
        or candidate is None
        or plan.source_revision != task.base_ref
        or implementation.content.commit_sha != candidate
        or implementation.source_revision != candidate
        or plan.artifact_id not in implementation.parent_artifact_ids
        or qa.content.status is not QaReportStatus.PASS
        or qa.source_revision != candidate
        or qa.parent_artifact_ids != (implementation.artifact_id,)
        or review.content.verdict is not ReviewVerdict.APPROVE
        or review.source_revision != candidate
        or review.parent_artifact_ids != (qa.artifact_id,)
    ):
        raise ValueError("DONE Task artifact lineage is incomplete")
    return RetryDeliveryResult(
        task=task,
        candidate_revision=candidate,
        artifact_ids=events[-1].artifact_ids,
        context_manifest_ids=tuple(item.context_manifest_id for item in result_artifacts),
        run_ids=tuple(item.producer.run_id for item in result_artifacts),
        event_ids=event_ids,
    )


def _terminal_failure_reason(reason: str) -> tuple[RetryClassification, str]:
    prefix, separator, detail = reason.partition(": ")
    try:
        classification = RetryClassification(prefix)
    except ValueError:
        classification = RetryClassification.PLATFORM_BUG
    safe_reason = detail if separator and detail else reason
    return classification, safe_reason or "Terminal Task requires human inspection"


def _suffix(delivery_id: str) -> str:
    return delivery_id.removeprefix("delivery_")


def _approval_operation_id(delivery_id: str) -> str:
    return f"approve_{_suffix(delivery_id)}"


def _designer_run_id(delivery_id: str) -> str:
    return f"run_designer_{_suffix(delivery_id)}"


def _planner_run_id(delivery_id: str) -> str:
    return f"run_planner_{_suffix(delivery_id)}"


def _planner_retry_run_id(delivery_id: str, checkpoint_sequence: int) -> str:
    identity = hashlib.sha256(f"{delivery_id}:{checkpoint_sequence}".encode()).hexdigest()[:32]
    return f"run_planner_retry_{identity}"


def _maximum_risk(risks: Iterable[RiskTier]) -> RiskTier:
    values = tuple(risks)
    ranks = {
        RiskTier.LOW: 0,
        RiskTier.NORMAL: 1,
        RiskTier.HIGH: 2,
        RiskTier.CRITICAL: 3,
    }
    return max(values, key=ranks.__getitem__)


def _task_constraints(
    profile: RepositoryProfile,
    design: TechnicalDesign,
    *,
    max_attempts: int = PRODUCTION_DELIVERY_MAX_ATTEMPTS,
) -> TaskConstraints:
    affected = tuple(
        sorted({path for component in design.components for path in component.affected_paths})
    )
    denied = tuple(
        sorted(
            {
                source.relative_path
                for source in profile.native_rules
                if source.relative_path.endswith(("AGENTS.md", "CONTRIBUTING.md"))
            }
        )
    )
    return TaskConstraints(
        allowed_paths=delivery_write_paths(affected),
        denied_paths=denied,
        allowed_commands=_task_commands(profile),
        max_attempts=max_attempts,
        notes=(
            "Production v0.1 is serial; bounded Coder runs may checkpoint and continue before QA."
        ),
    )


def _task_commands(profile: RepositoryProfile) -> tuple[str, ...]:
    commands = {
        "git status",
        "git diff",
        "git rev-parse",
        "git ls-files",
        "git show",
        # Read-only history and search; models reach for them constantly.
        "git grep",
        "git log",
    }
    build_commands = {
        BuildSystem.PYTHON: ("python", "python3", "pytest", "uv", "ruff", "mypy"),
        BuildSystem.MAVEN: ("mvn", "./mvnw", "java"),
        BuildSystem.GRADLE: ("gradle", "./gradlew", "java"),
        BuildSystem.GO: ("go",),
        BuildSystem.NPM: ("npm", "npx", "node"),
        BuildSystem.PNPM: ("pnpm", "node"),
        BuildSystem.YARN: ("yarn", "node"),
        BuildSystem.BUN: ("bun",),
        BuildSystem.CMAKE: ("cmake", "ctest"),
        BuildSystem.MESON: ("meson", "ninja"),
        BuildSystem.MAKE: ("make",),
        BuildSystem.BAZEL: ("bazel",),
        BuildSystem.SWIFT: SWIFT_VERIFICATION_COMMANDS,
    }
    for fact in profile.build_systems:
        commands.update(build_commands.get(fact.system, ()))
    return tuple(sorted(commands))


def _delivery_role_permissions(
    role: AgentRole,
    allowed_paths: tuple[str, ...],
    commands: tuple[str, ...],
) -> AgentPermissions:
    """Compile the current machine-enforced policy for one delivery role."""
    return AgentPermissions(
        read_paths=("**",),
        write_paths=delivery_write_paths(allowed_paths) if role is AgentRole.CODER else (),
        commands=commands,
        network=NetworkAccess.MODEL_ENDPOINT_ONLY,
    )


def _is_durable_git_revision(value: str) -> bool:
    return len(value) in {40, 64} and all(character in "0123456789abcdef" for character in value)


def _require_git_revision(repository_root: Path, revision: str) -> None:
    completed = subprocess.run(
        ("git", "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"),
        cwd=repository_root,
        env={
            "PATH": os.environ.get("PATH", os.defpath),
            "LANG": "C",
            "LC_ALL": "C",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if completed.returncode != 0 or completed.stdout.strip() != revision:
        raise ValueError("Requirement source revision is no longer available")


def _clean_git_head(repository_root: Path) -> str:
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LANG": "C",
        "LC_ALL": "C",
        "GIT_TERMINAL_PROMPT": "0",
    }

    def git(*arguments: str) -> str:
        completed = subprocess.run(
            ("git", *arguments),
            cwd=repository_root,
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if completed.returncode != 0:
            raise ValueError("target project is not a readable Git repository")
        return completed.stdout.strip()

    if Path(git("rev-parse", "--show-toplevel")).resolve() != repository_root.resolve():
        raise ValueError("target project must be the Git repository root")
    if git("status", "--porcelain"):
        raise ValueError("target project must be clean before dispatch")
    revision = git("rev-parse", "HEAD")
    if len(revision) < 40:
        raise ValueError("target project has no durable Git commit")
    return revision


def _continuation_context(
    config: ProductionConfig,
    facts: _ProjectFacts,
    dispatch: ContinuationDispatchRecord,
) -> tuple[ContextSource, ...]:
    """Rebuild durable remediation input after a process restart."""
    from ai_software_engineer.recovery.context import prerequisite_repair_context
    from ai_software_engineer.recovery.models import RecoveryScope, digest
    from ai_software_engineer.recovery.remediation import (
        remediation_context,
        require_repair_authority,
    )
    from ai_software_engineer.recovery.store import FileRecoveryStore

    scope = RecoveryScope(
        team_id=config.team_id,
        repository_id=dispatch.repository_id,
        repository_root=str(facts.workspace.repository_root),
        delivery_id=dispatch.source_delivery_id,
    )
    if dispatch.continuation_kind == "pre_execution_restart":
        from ai_software_engineer.recovery.restart import require_restart_dispatch, restart_context

        restart_store = FileRecoveryStore(
            facts.workspace.root / "state" / f"pre-execution-{dispatch.source_delivery_id}",
            scope=scope,
        )
        restart_plan = restart_store.get_restart_plan(dispatch.continuation_plan_sha256)
        authorization = restart_store.get_restart_authorization(restart_plan.plan_sha256)
        require_restart_dispatch(restart_plan, dispatch)
        if (
            not authorization.decision.approved
            or restart_plan.config_sha256 != digest(config.to_wire())
            or restart_plan.context_budget != PRODUCTION_DELIVERY_CONTEXT_BUDGET
        ):
            raise ValueError("restart approval or context policy changed")
        return restart_context(restart_plan)
    store = FileRecoveryStore(
        facts.workspace.root / "state" / f"candidate-verification-{dispatch.source_delivery_id}",
        scope=scope,
    )
    plan = store.get_verification_plan(dispatch.continuation_plan_sha256)
    repair = (
        store.get_repair_plan(dispatch.prerequisite_repair_sha256)
        if dispatch.prerequisite_repair_sha256 is not None
        else None
    )
    completion = store.get_remediation_evidence(
        plan.plan_sha256,
        repair.executor_prerequisite_sha256 if repair else None,
    )
    if (
        completion.verified
        or completion.evidence_sha256 != dispatch.continuation_sha256
        or plan.inputs.task_id != dispatch.source_task_id
        or plan.inputs.candidate_revision != dispatch.source_revision
    ):
        raise ValueError("continuation verifier lineage drifted")
    if repair is not None:
        require_repair_authority(store, repair, plan, completion, repair.native_checkpoint_sha256)
    sources = remediation_context(
        repository_root=scope.repository_root,
        source_delivery_id=scope.delivery_id,
        source_base_revision=dispatch.source_base_revision,
        candidate_revision=dispatch.source_revision,
        plan=plan,
        completion=completion,
        repair_plan=repair,
    )
    if (
        digest([item.to_wire() for item in sources]) != dispatch.continuation_context_sha256
        and repair is not None
    ):
        sources = (
            prerequisite_repair_context(repair, legacy_qa_description=True),
            *sources[1:],
        )
    if digest([item.to_wire() for item in sources]) != dispatch.continuation_context_sha256:
        raise ValueError("continuation context drifted")
    return sources


def _agent_definitions(
    dispatch: DeliveryAllocation,
    commands: tuple[str, ...],
    *,
    state_root: Path | None = None,
) -> dict[AgentRole, AgentDefinition]:
    constraints = dispatch.task.constraints
    allowed_paths = constraints.allowed_paths if constraints is not None else ()
    if state_root is not None:
        # Exact human-approved Coder scope grants extend only the runtime permission,
        # never the frozen Task constraints or its intent digest.
        granted = task_coder_scope_paths(state_root, dispatch.task)
        allowed_paths = (*allowed_paths, *(path for path in granted if path not in allowed_paths))
    definitions: dict[AgentRole, AgentDefinition] = {
        AgentRole.ORCHESTRATOR: AgentDefinition(
            id="agent_team_orchestrator",
            role=AgentRole.ORCHESTRATOR,
            version="v0.1",
            model="approved-execution-plan",
            provider="deterministic",
            permissions=AgentPermissions(
                read_paths=("**",),
                write_paths=(),
                commands=(),
                network=NetworkAccess.NONE,
                can_change_state=True,
            ),
            input_artifacts=(),
            output_artifacts=(ArtifactKind.PLAN,),
            max_retries=0,
            timeout_seconds=60,
        )
    }
    for phase in dispatch.phases:
        definitions[phase.role] = AgentDefinition(
            id=phase.agent_id,
            role=phase.role,
            version="v0.1",
            model=phase.model_selection.model,
            provider=phase.model_selection.provider,
            reasoning_effort=phase.model_selection.reasoning_effort,
            route_kind=phase.model_selection.route_kind,
            connection_mode=phase.model_selection.connection_mode,
            permissions=_delivery_role_permissions(phase.role, allowed_paths, commands),
            input_artifacts=_ROLE_INPUTS[phase.role],
            output_artifacts=_ROLE_OUTPUTS[phase.role],
            max_retries=0,
            timeout_seconds=_delivery_timeout_seconds(phase.role),
            token_budget=_delivery_token_budget(),
        )
    return definitions


def _delivery_timeout_seconds(role: AgentRole) -> int:
    try:
        return {
            AgentRole.CODER: 1_800,
            AgentRole.QA: 1_200,
            AgentRole.REVIEWER: 1_200,
        }[role]
    except KeyError as exc:
        raise ValueError(f"unsupported production delivery role: {role.value}") from exc


def _delivery_token_budget() -> int:
    budget = PRODUCTION_DELIVERY_CONTEXT_BUDGET
    return budget.max_input_tokens + budget.reserved_output_tokens


def _runtime_paths(workspace: RepositoryWorkspace) -> RuntimePaths:
    return RuntimePaths(
        database=str(workspace.directory("state") / "unused.sqlite3"),
        artifacts=str(workspace.directory("artifacts")),
        contexts=str(workspace.directory("contexts")),
        evaluation_events=str(workspace.directory("evaluations")),
        handoffs=str(workspace.directory("handoffs")),
        evidence=str(workspace.directory("evidence")),
        runs=str(workspace.directory("runs")),
    )


__all__ = [
    "ConfiguredStructuredClientFactory",
    "ProductionProjectDeliveryBackend",
    "StructuredClientFactory",
]
