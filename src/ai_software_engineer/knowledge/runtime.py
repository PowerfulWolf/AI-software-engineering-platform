"""Production composition of frozen knowledge for upstream and Delivery roles."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from ai_software_engineer.agents.structured import StructuredModelClient
from ai_software_engineer.context import ContextBundle, ContextSection, ContextSource, ContextStore
from ai_software_engineer.context.ports import ContextBudgetExceeded
from ai_software_engineer.domain import AgentDefinition, AgentRole, Task
from ai_software_engineer.domain.artifact import Artifact
from ai_software_engineer.domain.continuation import task_intent_sha256
from ai_software_engineer.domain.enums import TeamRole
from ai_software_engineer.knowledge.agents import (
    KnowledgeAwareStructuredClient,
    KnowledgeConsultationService,
    RepositoryInspection,
    knowledge_phase_timeout,
)
from ai_software_engineer.knowledge.assessment_validation import (
    StaticQaKnowledgeProjection,
)
from ai_software_engineer.knowledge.assessment_validation import (
    StaticQaKnowledgeScope as StaticQaKnowledgeScope,
)
from ai_software_engineer.knowledge.context import snapshot_from_sources
from ai_software_engineer.knowledge.context_reads import (
    requires_frozen_reads,
    retrieved_context_section,
)
from ai_software_engineer.knowledge.context_view import knowledge_context_view
from ai_software_engineer.knowledge.gaps import (
    KnowledgeGap,
    KnowledgeResolution,
    KnowledgeWaitPort,
)
from ai_software_engineer.knowledge.invocation import KnowledgeInvocationJournal
from ai_software_engineer.knowledge.legacy_scope import legacy_delivery_gaps, retain_legacy_snapshot
from ai_software_engineer.knowledge.models import (
    KnowledgeError,
    KnowledgeRunBinding,
    digest,
    text_digest,
)
from ai_software_engineer.knowledge.retrieval import KnowledgeRetrieval
from ai_software_engineer.knowledge.store import KnowledgeRecordStore
from ai_software_engineer.multi_directory.models import JointCheckpoint
from ai_software_engineer.orchestration.context import RunContextBuilder
from ai_software_engineer.work_queue.models import QueueClaim


def joint_knowledge_client(
    client: StructuredModelClient,
    checkpoint: JointCheckpoint,
    role: TeamRole,
    records_root: Path,
    retrieval: KnowledgeRetrieval | None = None,
    *,
    repository_inspection: tuple[RepositoryInspection, ...] = (),
) -> StructuredModelClient:
    repositories = tuple(sorted({p.result.repository_id for p in checkpoint.preparations}))
    if not repositories:
        return client
    snapshot = snapshot_from_sources(
        team_id=checkpoint.team_id,
        project_id=checkpoint.project_id,
        requirement_id=checkpoint.delivery_id,
        repository_ids=repositories,
        sources=tuple(
            (p.result.repository_id, source)
            for p in checkpoint.preparations
            for source in p.context_sources
        ),
    )
    identity = digest(("joint-knowledge-v2", checkpoint.checkpoint_sha256, role.value))
    binding = KnowledgeRunBinding(
        run_id="run_knowledge_" + identity[:32],
        role=role,
        team_id=checkpoint.team_id,
        project_id=checkpoint.project_id,
        requirement_id=checkpoint.delivery_id,
        repository_ids=repositories,
        source_revision=digest(
            tuple((unit.id, unit.base_revision) for unit in checkpoint.scope.units)
        ),
        context_manifest_id="ctx_" + identity,
        snapshot_sha256=snapshot.snapshot_sha256,
    )
    records = KnowledgeRecordStore(records_root)
    records.put("snapshots", snapshot.snapshot_sha256, snapshot)
    records.put("stage-contexts", binding.context_manifest_id, checkpoint)
    return KnowledgeAwareStructuredClient(
        client,
        binding,
        snapshot,
        records,
        retrieval,
        allow_repository_inspection=True,
        repository_inspection=repository_inspection,
        design_rechecks=checkpoint.knowledge_rechecks or (),
    )


class KnowledgeRoleClients(Protocol):
    def for_project(self, repository_root: Path, role: TeamRole) -> StructuredModelClient: ...


StaticQaScopeProvider = Callable[
    [Task, AgentDefinition, int, str | None, tuple[Artifact, ...], ContextBundle],
    StaticQaKnowledgeScope | None,
]


def append_knowledge_context(
    context: ContextBundle, store: ContextStore, *, name: str, uri: str, content: str
) -> ContextBundle:
    """Seal the exact delivered bytes under the ordinary Context identity and budget."""
    tokens = (len(content) + 3) // 4
    used = context.budget.used_input_tokens + tokens
    if used > context.budget.max_input_tokens:
        raise ContextBudgetExceeded("Required knowledge consultation exceeds Context budget")
    section = ContextSection(
        name=name,
        uri=uri,
        sha256=text_digest(content),
        tokens=tokens,
        content=content,
        priority=50,
    )
    updated = context.model_copy(
        update={
            "sections": (*context.sections, section),
            "budget": context.budget.model_copy(update={"used_input_tokens": used}),
        }
    )
    payload = updated.model_dump(mode="json", exclude={"context_id", "built_at"})
    return store.put(updated.model_copy(update={"context_id": "ctx_" + digest(payload)}))


class KnowledgeRunContextBuilder:
    """Consult frozen sources before constructing the final Delivery Agent request.

    Consultation is its own bounded, recorded role run. Its immutable receipt is a
    required section in the final Context, so downstream Artifacts inherit its lineage.
    """

    def __init__(
        self,
        delegate: RunContextBuilder,
        *,
        contexts: ContextStore,
        clients: KnowledgeRoleClients,
        repository_root: Path,
        records: KnowledgeRecordStore,
        team_id: str,
        project_id: str,
        repository_id: str,
        sources: tuple[ContextSource, ...],
        retrieval: KnowledgeRetrieval | None = None,
        wait_port: KnowledgeWaitPort | None = None,
        invocation_claim: Callable[[], QueueClaim] | None = None,
        invocation_timeout: Callable[[Task, QueueClaim], int | None] | None = None,
        static_qa_scope: StaticQaScopeProvider | None = None,
    ) -> None:
        self.delegate, self.contexts, self.clients = delegate, contexts, clients
        self.repository_root, self.records = repository_root, records
        self.team_id, self.project_id, self.repository_id = team_id, project_id, repository_id
        self.sources, self.retrieval = sources, retrieval
        self.wait_port = wait_port
        self.invocation_claim = invocation_claim
        self.invocation_timeout = invocation_timeout
        self.static_qa_scope = static_qa_scope

    def build(
        self,
        task: Task,
        agent: AgentDefinition,
        *,
        attempt: int,
        candidate_revision: str | None = None,
        input_artifacts: tuple[Artifact, ...] = (),
    ) -> ContextBundle:
        base = self.delegate.build(
            task,
            agent,
            attempt=attempt,
            candidate_revision=candidate_revision,
            input_artifacts=input_artifacts,
        )
        if agent.role is AgentRole.ORCHESTRATOR:
            return base
        static_scope = (
            self.static_qa_scope(task, agent, attempt, candidate_revision, input_artifacts, base)
            if self.static_qa_scope is not None and agent.role is AgentRole.QA
            else None
        )
        if static_scope is not None and (
            static_scope.task_id != task.id
            or static_scope.attempt != attempt
            or static_scope.source_revision != base.source_revision
            or (candidate_revision is not None and candidate_revision != base.source_revision)
        ):
            raise ValueError("static QA knowledge scope does not match the current run")
        requirement_id = task.id
        for source in self.sources:
            if source.uri.startswith("joint://"):
                requirement_id = source.uri.split("/")[2]
        snapshot = snapshot_from_sources(
            team_id=self.team_id,
            project_id=self.project_id,
            requirement_id=requirement_id,
            repository_ids=(self.repository_id,),
            sources=tuple((self.repository_id, source) for source in self.sources),
        )
        # Old prerequisite continuations omitted joint context on their first run.
        # Retain that exact gap scope for the same Task/role/candidate on resume;
        # the Requirement approval facade separately proves its native ownership.
        legacy_gaps = legacy_delivery_gaps(
            self.records,
            task_id=task.id,
            role=TeamRole(agent.role.value),
            team_id=self.team_id,
            project_id=self.project_id,
            repository_id=self.repository_id,
            source_revision=base.source_revision,
        )
        if requirement_id != task.id and legacy_gaps:
            legacy_snapshot = snapshot_from_sources(
                team_id=self.team_id,
                project_id=self.project_id,
                requirement_id=task.id,
                repository_ids=(self.repository_id,),
                sources=tuple((self.repository_id, source) for source in self.sources),
            )
            retained = tuple(
                retain_legacy_snapshot(
                    legacy_snapshot, gap, contexts=self.contexts, records=self.records
                )
                for gap in legacy_gaps
            )
            if any(item != retained[0] for item in retained):
                raise KnowledgeError("LEGACY_KNOWLEDGE_SCOPE_CHANGED")
            requirement_id, snapshot = task.id, retained[0]
        self.records.put("snapshots", snapshot.snapshot_sha256, snapshot)
        resolutions = []
        for gap in self.records.list("gaps", KnowledgeGap):
            if (
                gap.binding.team_id,
                gap.binding.project_id,
                gap.binding.requirement_id,
                gap.binding.task_id,
                gap.binding.role,
                gap.binding.snapshot_sha256,
            ) != (
                self.team_id,
                self.project_id,
                requirement_id,
                task.id,
                TeamRole(agent.role.value),
                snapshot.snapshot_sha256,
            ):
                continue
            gap.validate_integrity()
            resolution = self.records.find("gap-resolutions", gap.gap_id, KnowledgeResolution)
            if resolution is not None:
                resolution.validate_integrity()
                resolutions.append(resolution)
        if resolutions:
            content = json.dumps(
                [
                    item.to_wire()
                    for item in sorted(resolutions, key=lambda item: item.resolution_id)
                ],
                ensure_ascii=False,
                sort_keys=True,
            )
            base = append_knowledge_context(
                base,
                self.contexts,
                name="knowledge.resolutions",
                uri="knowledge-resolution://" + text_digest(content),
                content=content,
            )
        binding = KnowledgeRunBinding(
            run_id="run_knowledge_"
            + digest(
                (base.context_id, snapshot.snapshot_sha256)
                if static_scope is None
                else (base.context_id, snapshot.snapshot_sha256, static_scope.to_wire())
            )[:32],
            task_id=task.id,
            role=TeamRole(agent.role.value),
            team_id=self.team_id,
            project_id=self.project_id,
            requirement_id=requirement_id,
            repository_ids=(self.repository_id,),
            source_revision=base.source_revision,
            context_manifest_id=base.context_id,
            snapshot_sha256=snapshot.snapshot_sha256,
        )
        for_task = getattr(self.clients, "for_task", None)
        client = (
            for_task(self.repository_root, binding.role, task.id)
            if callable(for_task)
            else self.clients.for_project(self.repository_root, binding.role)
        )
        projection = (
            StaticQaKnowledgeProjection(
                scope=static_scope, parent_context_manifest_id=base.context_id
            )
            if static_scope is not None
            else None
        )
        timeout = knowledge_phase_timeout(binding.role, agent.timeout_seconds)
        if self.invocation_timeout is not None:
            if self.invocation_claim is None:
                raise KnowledgeError("KNOWLEDGE_TIMEOUT_REQUIRES_ACTUAL_CLAIM")
            frozen_timeout = self.invocation_timeout(task, self.invocation_claim())
            if frozen_timeout is not None:
                timeout = frozen_timeout
        consultation = KnowledgeConsultationService(
            client,
            self.records,
            self.retrieval,
            wait_port=self.wait_port,
            allow_repository_inspection=True,
            invocation_journal=KnowledgeInvocationJournal(
                self.records, claimed=self.invocation_claim
            ),
        ).consult(
            binding,
            snapshot,
            (
                # A bounded view, not the full role context: the role run itself still
                # receives everything; knowledge calls only choose queries and judge evidence.
                {"task": task.to_wire(), "context": knowledge_context_view(base)}
                if static_scope is None
                else StaticQaKnowledgeProjection(
                    scope=static_scope, parent_context_manifest_id=base.context_id
                ).consultation_payload()
            ),
            timeout_seconds=timeout,
            static_qa_projection=projection,
            # Later attempts of the same Task role reuse the sealed intent/verdict while
            # the approved intent, resolutions and knowledge snapshot are unchanged.
            reuse_key=digest(
                (
                    "knowledge-consultation-reuse-v1",
                    self.team_id,
                    self.project_id,
                    requirement_id,
                    task.id,
                    task_intent_sha256(task),
                    binding.role.value,
                    snapshot.snapshot_sha256,
                    static_scope.to_wire() if static_scope is not None else None,
                    sorted(item.resolution_id for item in resolutions),
                )
            ),
        )
        if requires_frozen_reads(base):
            reads = retrieved_context_section(consultation, self.records)
            base = append_knowledge_context(
                base, self.contexts, name=reads.name, uri=reads.uri, content=reads.content
            )
        return append_knowledge_context(
            base,
            self.contexts,
            name="knowledge.consultation",
            uri="knowledge://consultations/" + consultation.consultation_sha256,
            content=json.dumps(consultation.to_wire(), ensure_ascii=False, sort_keys=True),
        )
