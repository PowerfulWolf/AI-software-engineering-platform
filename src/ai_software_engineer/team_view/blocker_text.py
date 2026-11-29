"""Chinese read-side wording for durable delivery blockage facts.

The journal, Task and Operation records intentionally keep their original bytes.  This
module is only a presentation adapter: it recognizes the stable platform messages that
predate the Chinese console and leaves identifiers, digests and error codes intact.
"""

from __future__ import annotations

import json
import re

from ai_software_engineer.agents.diagnostics import safe_diagnostic

# The Chinese UI copy intentionally uses full-width punctuation.
# ruff: noqa: E501, RUF001


_EXACT: dict[str, str] = {
    "Prepare every selected directory.": "准备所有已选择的代码目录。",
    "Requirement project prepared. Discuss your requirement in this workspace.": "需求项目已准备好，请在此工作区描述并讨论需求。",
    "Discover one product across all prepared directories.": "Product Agent 将梳理所有已准备代码目录的统一需求。",
    "Revise the unified ProductSpec.": "Product Agent 将根据本次回复修订统一产品规格。",
    "Reply to the Product Agent questions.": "请回答 Product Agent 的问题。",
    "Review product_spec and approve this exact checkpoint, or reply with revisions.": "请审阅本版产品规格并批准，或回复需要修改的内容。",
    "Design all participating repositories against the approved product.": "Designer 将依据已批准的产品规格设计所有参与交付的代码仓库。",
    "Plan the bounded repository order and joint integration checks.": "Planner 将制定有界的仓库交付顺序与联合集成检查计划。",
    "Execute each repository with independent QA and Reviewer.": "按计划交付各代码仓库，并由独立 QA 和 Reviewer 验证。",
    "Resume with the exact approved knowledge resolution.": "使用本次已批准的精确知识解答继续交付。",
    "Resolve the recorded project specification conflicts before a new intake.": "请先处理已记录的项目规范冲突，再开始接收新需求。",
    "Requirement closed by user; delivery history is retained.": "需求已由用户关闭，交付历史仍完整保留。",
    "Requirement restarted; continue delivery from the retained checkpoint.": "需求已重新打开，请从保留的交付进度继续。",
    (
        "Design recheck requested. Continue to inspect the retained questions "
        "against approved Product facts and exact repository revisions. "
        "This is not approval of proposed behavior changes; budgets are unchanged."
    ): "已请求重新核对设计。请继续依据已批准的产品事实和精确仓库版本检查保留的问题。这不代表批准拟议的行为变更，执行预算保持不变。",
    "Designer stopped safely (DesignerOutputRejected)": "技术设计输出未通过校验（DesignerOutputRejected），请检查设计及失败记录。",
    "REQUEST_HUMAN": "需要人工处理后再继续交付。",
    "A child delivery or integration requires recovery.": "子交付或联合集成需要恢复。",
    (
        "Delivery is blocked by a child delivery or integration requiring recovery. "
        "The child finding requests human involvement; no repair or usable approval is "
        "established by the supplied hashes alone."
    ): "子交付或联合集成需要恢复，当前交付已阻塞。子任务发现需要人工介入；仅凭现有摘要无法建立可用修复或批准。",
    (
        "Required context exceeds the configured input budget; no model retry."
    ): "所需上下文超过配置的输入上限，不能重试模型。",
    ("Required context exceeds the configured input budget; no automatic retry."): (
        "所需上下文超过平台输入容量，交付已暂停。"
        "请由平台调整输入装配后，为原需求准备保留完整开发进度的恢复方案。"
    ),
    (
        "BUDGET_EXHAUSTED: Required context exceeds the configured input budget; "
        "no automatic retry."
    ): "BUDGET_EXHAUSTED：所需上下文超过配置的输入上限，不能自动重试。",
    "Coder requested continuation after the configured run budget": "Coder 已用完本轮连续执行次数，但实现尚未完成，需要创建恢复任务后继续。",
    "Coder made no plan progress in 3 consecutive runs; stopped before spending the remaining run budget": "Coder 连续 3 轮没有完成任何新步骤，平台已提前停止以免空耗额度；请查看最新进度记录里的阻塞说明（常见是需要补充文件范围），处理后创建恢复任务继续。",
    "QA verification could not complete in the current environment": "QA 未能在当前环境完成验证；候选代码已保留，继续交付时只会重新执行 QA/Review。",
    "Candidate verification stopped before a sealed result was produced.": "候选验证在封存结果生成前停止。",
    "Candidate verification passed; continue the delivery acceptance policy.": "候选验证已通过，请继续执行交付验收策略。",
    "Continue the delivery to create and approve a fresh verification plan.": "请继续交付，以创建并批准新的验证计划。",
    "A successor verification plan replaced this consumed plan.": "后续验证计划已替代本次已消费的计划。",
    "QA candidate verification is active or awaiting resume.": "QA 候选验证正在执行或等待恢复。",
    "Reviewer candidate verification is active or awaiting resume.": "Reviewer 候选验证正在执行或等待恢复。",
    "Verify the complete pinned candidate set together.": "请对已固定的完整候选集合执行联合验证。",
    "Joint integration failed. Preserve candidates and inspect command evidence; do not merge independently.": "联合集成失败。请保留候选并检查命令证据，不要单独合并。",
    "Joint candidates passed repository QA/Review and integration. Review the candidate set before merging; nothing was pushed.": "所有候选已通过仓库 QA、Review 和联合集成。合并前请检查候选集合；平台没有推送代码。",
    "The repository candidate passed native QA and Review. Review the candidate before merging; nothing was pushed.": "仓库候选已通过原生 QA 和 Review。合并前请检查候选；平台没有推送代码。",
    "Resume only incomplete repository deliveries.": "仅恢复尚未完成的仓库交付。",
    "No automatic continuation is available; inspect the terminal Task and use explicit recovery if it contains uncommitted Coder work.": "当前没有可自动继续的路径；请检查终态 Task，如有未提交的 Coder 改动则使用明确的恢复流程。",
    "Review and approve the exact Coder recovery plan.": "请检查并批准精确的 Coder 恢复计划。",
    "Review and approve the exact omitted file paths.": "请检查并批准精确的遗漏文件路径。",
    "Approve one new Coder Run on the exact stopped workspace.": "请在已停止的精确工作区上批准一次新的 Coder 执行。",
    "Approve the exact omitted file paths before capturing retained work.": "请先批准精确的遗漏文件路径，再封存保留的改动。",
    "Inspect the captured Coder changes, then rerun request resume with this exact plan digest and an approval reference.": "请检查已封存的 Coder 改动，然后携带该精确计划摘要和批准引用重新请求恢复。",
    "Waiting for recovery": "等待恢复。",
    "Current recovery source or target facts do not match": "当前恢复来源或目标事实不匹配。",
    "Manager operation failed; inspect durable delivery facts.": "Manager 操作失败，请检查持久化的交付事实。",
    "Manager rejected the operation; inspect current delivery facts.": "Manager 拒绝了该操作，请检查当前交付事实。",
    "The previous joint integration command failed. Produce a fresh, complete integration plan using the recorded command evidence.": "上一次联合集成命令失败。请依据已记录的命令证据生成新的完整联合集成计划。",
    "candidate review prompt exceeds its configured Context budget": "候选验证上下文超过配置预算，平台在模型调用前安全停止；请缩小精确验证范围或生成新的验证计划。",
    "candidate read snapshot exceeds its bounded context budget": "候选读取快照超过有界上下文预算，平台未调用模型；请缩小精确验证范围或生成新的验证计划。",
    "required candidate source exceeds its bounded budget": "候选必需源码超过有界预算，平台未调用模型；请修订精确验证范围后再继续。",
    "ContextBudgetExceeded": "候选验证上下文超过配置预算，平台未调用模型；请修订精确验证范围后再继续。",
    "Responses provider returned HTTP 409": "Responses 模型服务返回 HTTP 409，当前模型调用未完成；请检查路由状态后再继续。",
    "AUTHENTICATION_ERROR": "模型服务认证失败，当前阶段未完成；请检查模型凭据和路由配置后再继续。",
    "RATE_LIMITED": "模型服务触发限流，当前阶段未完成；请等待限流恢复或使用已配置的备用路由。",
    "TIMEOUT": "模型服务或执行器超时，当前阶段未完成；请检查服务可用性后再继续。",
    "UNKNOWN_EVIDENCE_REFERENCE": "模型产物引用了不存在的证据，QA/Review 结果未被接受；请让 Coder 按该 finding 修正后重新验证。",
    "ARTIFACT_VALIDATION": "角色产物未通过完整性校验，平台拒绝推进阶段；请保留原记录并按失败原因恢复。",
    "Delivery is not configured for live execution": "首个 Coder 启动前执行配置不可用，平台已安全停止；请检查模型路由和凭据后批准精确重启。",
}

_REPOSITORY_BLOCKED = re.compile(r"^Repository (?P<repository>.+?) is BLOCKED; (?P<detail>.*)$")
_ROLE_FAILURE = re.compile(
    r"^(?:(?:TRANSIENT_INFRA|NONTRANSIENT_INFRA|POLICY_VIOLATION|INVALID_OUTPUT|"
    r"VERIFICATION_INCONCLUSIVE|WORK_INTERRUPTED):\s*)?(?P<role>Coder|QA|Reviewer) failed at attempt "
    r"(?P<attempt>\d+): (?P<detail>.*)$"
)
_NATIVE_PROVIDER_FAILURE = re.compile(
    r"^(?:(?:coder|qa|reviewer) run run_[0-9a-z]+ failed: )?"
    r"Codex CLI provider execution failed; cause=[A-Z0-9_]+; returncode=-?\d+; "
    r"stdout_sha256=[0-9a-f]{64}; stderr_sha256=[0-9a-f]{64}$"
)
_KNOWLEDGE_FAILURE = re.compile(
    r"^(?:(?:TRANSIENT_INFRA|NONTRANSIENT_INFRA|BUDGET_EXHAUSTED|POLICY_VIOLATION):\s*)?"
    r"(?P<role>coder|qa|reviewer) knowledge "
    r"(?P<phase>preparation|assessment|intent) failed:\s*"
    r"(?P<code>[A-Z0-9_:-]+)$",
    re.IGNORECASE,
)
_RECOVERY_APPROVAL_ROUTE = re.compile(
    r"^Route the blocked delivery to the existing exact recovery approval associated "
    r"with approval_sha256 (?P<sha>[0-9a-f]{64})\. Do not reset task state or replay "
    r"any consumed approval\.$"
)


_PLAN_CAPACITY = re.compile(
    r"需求过大：技术方案有 (?P<steps>[0-9]+) 个实现步骤，"
    r"超过单个需求的工作容量 (?P<capacity>[0-9]+)"
    r"（每次 Coder 最多 (?P<per_run>[0-9]+) 步 × (?P<runs>[0-9]+) 次）。"
    r"请把需求拆分成更小的需求，或合并实现步骤后重新设计。"
)
_JOINT_PLAN_REJECTION = re.compile(
    r"Rejected plan [0-9a-f]{64}: (?P<detail>[^\n]+)\. Correct the plan on resume\."
)
_PLANNER_INVALID_PREFIX = "Planner Agent output is invalid: "


def _plan_capacity_blocker(text: str) -> str | None:
    """Translate only the exact PlanExceedsWorkCapacity sentence and its two fixed wrappers.

    Forms: the bare domain message, the joint PLANNING ``Rejected plan <sha>: ...``
    next_action and ``Planner Agent output is invalid: ...``.  Every form is a
    whole-text match; quoted or extended text keeps its existing wording.
    """
    joint = _JOINT_PLAN_REJECTION.fullmatch(text)
    detail = joint.group("detail") if joint else text.removeprefix(_PLANNER_INVALID_PREFIX)
    match = _PLAN_CAPACITY.fullmatch(detail)
    if match is None:
        return None
    return (
        f"需求过大：技术方案有 {match.group('steps')} 个实现步骤，"
        f"超过单个需求的工作容量（上限 {match.group('capacity')} 步，"
        f"每次 Coder 最多 {match.group('per_run')} 步 × {match.group('runs')} 次），"
        "平台未启动 Coder。请把需求拆成更小的几个需求后分别提交。"
    )


def _repository_blocker(text: str) -> str | None:
    match = _REPOSITORY_BLOCKED.fullmatch(text)
    if match is None:
        return None
    repository = match.group("repository")
    detail = match.group("detail").strip()
    if detail == (
        "inspect its native checkpoint. Completed repositories are retained; "
        "joint delivery is not DONE."
    ):
        return f"代码仓库 {repository} 已阻塞；已完成的仓库会保留，联合交付尚未完成。"
    if detail.startswith("PLANNING (INVARIANT_VIOLATION): Planner stopped safely"):
        return f"代码仓库 {repository} 已阻塞；计划阶段校验失败（INVARIANT_VIOLATION），Planner 已安全停止。"
    return f"代码仓库 {repository} 已阻塞；请检查该仓库的交付检查点。"


def _coder_output_diagnostic(detail: str) -> str | None:
    detail = re.sub(r"^coder run run_[0-9a-z]+ failed: ", "", detail, count=1)
    if not detail.startswith("Codex CLI returned invalid structured output;"):
        return None
    if re.search(r"(?:^|;\s*)cause=GIT_CONTRACT(?:;|$)", detail):
        return "开发报告未通过代码与工作区校验，具体旧校验子因未保存，不能据此认定开发完成"
    if not re.search(r"(?:^|;\s*)cause=WORK_SLICE(?:;|$)", detail):
        return None
    rule = re.search(r"(?:^|;\s*)validation_rule=([A-Z_]+)(?:;|$)", detail)
    reasons = {
        "PARTIAL_CANDIDATE": "本轮仍有后续步骤，只能保存开发进度，完整候选未接纳",
        "UNSELECTED_COMPLETION": "本轮报告把未选定的后续步骤记为完成，平台未接纳报告",
        "DEFERRED_STEPS": "开发进度遗漏了后续待完成步骤，平台未接纳报告",
        "STEP_PARTITION": "开发进度未完整列出已完成和待完成步骤，平台未接纳报告",
        "PRIOR_COMPLETION": "开发进度撤回了此前已完成的步骤，平台未接纳报告",
        "SOURCE_REVISION": "开发报告未绑定当前代码基线，平台未接纳报告",
        "TASK_BINDING": "开发报告不属于当前任务切片，平台未接纳报告",
        "OUTPUT_KIND": "本轮报告类型不符合开发切片约定，平台未接纳报告",
        "INPUT_CONTRACT": "当前开发切片不满足执行前提，平台未接纳报告",
    }
    return reasons.get(rule[1] if rule else "", "开发报告不符合本轮步骤约定，平台未接纳报告")


_QUOTA_RESET = re.compile(r"resets? (?:at )?([0-9][0-9:]*\s?[ap]m(?: \([A-Za-z_/]{1,40}\))?)", re.I)


def quota_exhausted_reason(detail: str) -> str:
    """Name the exhausted quota and leave the route decision to the operator."""
    reset = _QUOTA_RESET.search(detail)
    when = f"（预计 {reset.group(1)} 恢复）" if reset else ""
    return (
        f"模型订阅额度已用完{when}，平台不会自动切换模型；请决定：在“设置 → 模型路由”"
        "把该角色的备用模型移到首位并应用后点击“继续交付”，或等额度恢复后直接点击“继续交付”"
    )


def _native_provider_failure_detail(detail: str) -> tuple[str, str | None]:
    metadata, marker, encoded = detail.partition("; main_error=")
    if not marker or _NATIVE_PROVIDER_FAILURE.fullmatch(metadata) is None:
        return detail, None
    # The diagnostic is data: exclude it from reason and Run/hash selection even
    # when malformed, and never expose extra fields after its first JSON value.
    if not encoded.startswith('"'):
        return metadata, None
    try:
        summary, _ = json.JSONDecoder().raw_decode(encoded)
    except (ValueError, RecursionError):
        return metadata, None
    if not isinstance(summary, str):
        return metadata, None
    return metadata, safe_diagnostic(summary) or None


def _role_failure(text: str) -> str | None:
    match = _ROLE_FAILURE.fullmatch(text)
    if match is None:
        return None
    role, attempt, detail = match.group("role"), match.group("attempt"), match.group("detail")
    detail, main_error = _native_provider_failure_detail(detail)
    run_id = re.search(r"\brun_[0-9a-z]+\b", detail)
    digests = re.findall(r"\b[0-9a-f]{64}\b", detail)
    if output_reason := _coder_output_diagnostic(detail):
        reason = output_reason
    elif detail.startswith("工程执行已中断。草稿已保留。"):
        reason = "工程执行中断，草稿已保留，由工程团队核对并处理"
    elif "candidate review prompt exceeds its configured Context budget" in detail:
        reason = "候选验证上下文超过配置预算，平台在模型调用前安全停止"
    elif "candidate read snapshot exceeds its bounded context budget" in detail:
        reason = "候选读取快照超过有界上下文预算，平台未调用模型"
    elif "required candidate source exceeds its bounded budget" in detail:
        reason = "候选必需源码超过有界预算，平台未调用模型"
    elif "ContextBudgetExceeded" in detail:
        reason = "候选验证上下文超过配置预算，平台未调用模型"
    elif "Responses provider returned HTTP 409" in detail:
        reason = "Responses 模型服务返回 HTTP 409，当前模型调用未完成"
    elif "Codex CLI left changes after a failed execution" in detail and re.search(
        r"returncode=-[2-9][0-9]*(?:;|$)|returncode=-1[0-9]+(?:;|$)", detail
    ):
        reason = f"{role} 执行被中断，改动已保留，但未产出可接纳的报告，等待精确恢复审批"
    elif "AUTHENTICATION_ERROR" in detail:
        reason = "模型服务认证失败，当前阶段未完成"
    elif "QUOTA_EXHAUSTED" in detail or "insufficient_quota" in detail:
        reason = quota_exhausted_reason(detail)
    elif "RATE_LIMITED" in detail:
        reason = "模型服务触发限流，当前阶段未完成"
    elif "Codex CLI left changes after an interrupted execution; cause=TIMEOUT" in detail:
        reason = f"{role} 执行超时，改动已保留，但未产出可接纳的报告，等待精确恢复审批"
    elif "TIMEOUT" in detail or "provider timeout" in detail.lower():
        reason = "模型服务或执行器超时，当前阶段未完成"
    elif "UNKNOWN_EVIDENCE_REFERENCE" in detail:
        reason = "模型产物引用了不存在的证据，QA/Review 结果未被接受"
    elif "ARTIFACT_VALIDATION" in detail:
        reason = "角色产物未通过完整性校验，平台拒绝推进阶段"
    elif "WorktreeAlreadyExists" in detail:
        reason = (
            "Coder 启动前发现目标分支或工作区已被其他保留任务占用，平台已安全停止并等待精确重启审批"
        )
    elif "not configured for live execution" in detail:
        reason = "首个 Coder 启动前执行配置不可用，平台已安全停止并等待精确重启审批"
    elif "failed provider route left repository changes" in detail:
        if match := re.search(
            r"provider_diagnostic=Responses provider returned HTTP (\d{3})", detail
        ):
            reason = (
                "提供方路由失败后仓库仍有改动；模型服务返回 HTTP "
                f"{match.group(1)}，改动已保留，等待精确恢复审批"
            )
        elif "provider_diagnostic=Responses provider is unavailable" in detail:
            reason = "提供方路由失败后仓库仍有改动；模型服务暂不可用，改动已保留，等待精确恢复审批"
        else:
            reason = "提供方路由失败后仓库仍有改动，改动已保留，等待精确恢复审批"
    elif "Codex CLI provider execution failed" in detail:
        reason = "Codex CLI 模型服务执行失败"
    elif (
        "interrupted execution left repository changes" in detail
        or "left a dirty worktree" in detail
    ):
        reason = "执行中断后工作区仍有未确认改动，平台已暂停并等待精确恢复审批"
    else:
        reason = "执行失败，原始诊断已封存"
    facts = [f"主错误摘要：{main_error}"] if main_error else []
    if run_id:
        facts.append(f"执行记录 {run_id.group(0)}")
    facts.extend(f"证据摘要 {digest}" for digest in digests[:2])
    suffix = "；".join(facts)
    return f"{role} 第 {attempt} 次执行失败：{reason}" + (f"；{suffix}" if suffix else "") + "。"


def _knowledge_failure(text: str) -> str | None:
    local = re.fullmatch(
        r"(?:TRANSIENT_INFRA:\s*)?(coder|qa|reviewer) knowledge preparation "
        r"reached local time limit",
        text,
        re.IGNORECASE,
    )
    if local:
        role = {"coder": "Coder", "qa": "QA", "reviewer": "Reviewer"}[local[1].lower()]
        return f"{role} 知识准备达到本地执行时限，尚未开始该角色执行；请检查并批准精确恢复计划。"
    match = _KNOWLEDGE_FAILURE.fullmatch(text)
    if match is None:
        return None
    role = {"coder": "Coder", "qa": "QA", "reviewer": "Reviewer"}[match.group("role").lower()]
    phase = {
        "preparation": "准备",
        "assessment": "评估",
        "intent": "意图分析",
    }[match.group("phase").lower()]
    code = match.group("code").upper()
    return f"{role} 知识{phase}失败（原因代码：{code}），请检查模型服务后再继续。"


def _recovery_approval_route(text: str) -> str | None:
    match = _RECOVERY_APPROVAL_ROUTE.fullmatch(text)
    if match is None:
        return None
    return (
        "请将阻塞交付转入已存在且精确匹配的恢复审批（审批摘要 "
        f"{match.group('sha')}）。不要重置任务状态，也不要重复使用已消费的审批。"
    )


def localize_blocking_text(value: str | None) -> str | None:
    """Return Chinese console wording while preserving safe opaque identifiers."""

    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return text
    exact = _EXACT.get(text)
    if exact is not None:
        return exact
    plan_capacity = _plan_capacity_blocker(text)
    if plan_capacity is not None:
        return plan_capacity
    repository = _repository_blocker(text)
    if repository is not None:
        return repository
    role_failure = _role_failure(text)
    if role_failure is not None:
        return role_failure
    knowledge_failure = _knowledge_failure(text)
    if knowledge_failure is not None:
        return knowledge_failure
    if text == (
        "Delivery is blocked because a sub-delivery or joint integration requires "
        "recovery and the child finding requests human handling."
    ):
        return "子交付或联合集成需要恢复，子任务发现需要人工处理。"
    recovery_route = _recovery_approval_route(text)
    if recovery_route is not None:
        return recovery_route
    if text == (
        "Resume the existing delivery task only after the exact recovery approval is "
        "confirmed and the authorized recovery path is available."
    ):
        return "确认精确恢复审批并具备授权恢复路径后，才能恢复现有交付任务。"
    if text == "Authorized human recovery approver or delivery owner":
        return "已授权的人工恢复审批人或交付负责人"
    if text.startswith("Coder recovery stopped safely:"):
        return "Coder 恢复已安全停止，请检查失败记录和恢复证据后再继续。"
    if text.startswith("Coder 恢复已安全停止："):
        return "Coder 恢复已安全停止，请检查失败记录和恢复证据后再继续。"
    if text.startswith(("CONTEXT_BUDGET_EXHAUSTED:", "CONTEXT_CAPACITY:")):
        return (
            "执行上下文超过平台输入容量，模型尚未调用；本次未消耗自动重试额度。"
            "请由平台调整上下文装配或执行能力后，再为原需求准备新的精确恢复方案。"
        )
    if text.startswith("BUDGET_EXHAUSTED") and "上下文" in text:
        return "上下文预算已用尽，平台不会自动重试模型；请缩小精确验证范围后再继续。"
    if "WorktreeAlreadyExists" in text:
        return "Coder 启动前发现目标分支或工作区已被其他保留任务占用，平台已安全停止并等待精确重启审批。"
    if "not configured for live execution" in text:
        return "首个 Coder 启动前执行配置不可用，平台已安全停止并等待精确重启审批。"
    if text.startswith("Pre-execution restart stopped safely:"):
        return "Coder 启动前重启已安全停止，请检查失败记录和恢复证据后再继续。"
    if text.startswith("Coder 启动前重启已安全停止："):
        return "Coder 启动前重启已安全停止，请检查失败记录和恢复证据后再继续。"
    if text.startswith("Coder recovery contains an unsafe changed path"):
        return "Coder 恢复包含不安全的改动路径，平台已拒绝本次恢复。"
    if text.startswith("failed Coder identity is missing, unsafe or ambiguous") or text.startswith(
        "recoverable Coder identity is missing, unsafe or ambiguous"
    ):
        return "系统未能确认唯一且可信的 Coder 执行记录，本次自动恢复已安全停止。"
    if text.startswith("QA verification could not complete in the current environment"):
        return _EXACT["QA verification could not complete in the current environment"]
    if text.startswith("Rejected plan "):
        return "计划未通过校验，阶段已阻塞；请在恢复时修正计划并保留原错误证据。"
    if text.startswith("SPEC_CONFLICT"):
        return "项目规范与平台安全策略冲突，需要人工决定后才能继续。"
    if text.startswith("Manager:"):
        return "Manager 协调：请检查当前前提并完成恢复。"
    if text.startswith("Repository ") and " is BLOCKED" in text:
        return "代码仓库任务已阻塞，请检查对应交付检查点。"
    if text.startswith("Approve "):
        return "请批准精确的恢复计划后继续。"
    if text.startswith("Review and approve "):
        return "请检查并批准精确计划后继续。"
    if text.startswith("Inspect "):
        return "请检查当前交付记录和证据后再继续。"
    if text.startswith("Continue "):
        return "请继续交付以恢复当前流程。"
    return text


__all__ = ["localize_blocking_text"]
