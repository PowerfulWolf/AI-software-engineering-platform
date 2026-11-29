# ruff: noqa: E501, RUF001
"""Capacity-exceeded Planner rejections in the reader and browser wording adapters."""

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from ai_software_engineer.domain.execution_window import PlanExceedsWorkCapacity
from ai_software_engineer.team_view.blocker_text import localize_blocking_text

_APP = Path(__file__).parents[2] / "src/ai_software_engineer/team_view/app.js"
_GENERIC_REJECTED_PLAN = "计划未通过校验，阶段已阻塞；请在恢复时修正计划并保留原错误证据。"
_GENERIC_ROLE_FAILURE = "执行失败，原始诊断已封存"
_SPLIT_ADVICE = "请把需求拆成更小的几个需求后分别提交"
_NUMBERS: tuple[tuple[int, int, int, int], ...] = ((31, 27, 3, 9), (12, 9, 3, 3), (100, 48, 16, 3))


def _capacity_message(steps: int = 31, capacity: int = 27, per_run: int = 3, runs: int = 9) -> str:
    return str(
        PlanExceedsWorkCapacity(
            step_count=steps, capacity=capacity, max_steps_per_run=per_run, coder_runs=runs
        )
    )


def _plan_digest(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def _joint_rejection(detail: str, label: str = "plan") -> str:
    # Same shape as multi_directory.service.compile_joint_plan's PLANNING next_action.
    return f"Rejected plan {_plan_digest(label)}: {detail}. Correct the plan on resume."


def _expected(steps: int, capacity: int, per_run: int, runs: int) -> str:
    return (
        f"需求过大：技术方案有 {steps} 个实现步骤，超过单个需求的工作容量"
        f"（上限 {capacity} 步，每次 Coder 最多 {per_run} 步 × {runs} 次），"
        f"平台未启动 Coder。{_SPLIT_ADVICE}。"
    )


def _joint_cases() -> list[tuple[str, str, tuple[int, int, int, int]]]:
    return [
        (_joint_rejection(_capacity_message(*numbers), str(numbers)), _expected(*numbers), numbers)
        for numbers in _NUMBERS
    ]


def _bare_and_invalid_cases() -> list[tuple[str, str, tuple[int, int, int, int]]]:
    cases = []
    for numbers in _NUMBERS:
        message = _capacity_message(*numbers)
        cases.append((message, _expected(*numbers), numbers))
        cases.append((f"Planner Agent output is invalid: {message}", _expected(*numbers), numbers))
    return cases


def _other_planner_failures() -> list[tuple[str, str]]:
    unknown = "Planner Agent output is invalid: plan references unknown write unit"
    return [
        (
            _joint_rejection("plan references unknown write unit", "other"),
            _GENERIC_REJECTED_PLAN,
        ),
        (
            "Repository repo-a is BLOCKED; PLANNING (INVARIANT_VIOLATION): Planner stopped safely (PlanningStageError)",
            "代码仓库 repo-a 已阻塞；计划阶段校验失败（INVARIANT_VIOLATION），Planner 已安全停止。",
        ),
        (unknown, unknown),
        ("Planner Agent output is invalid", "Planner Agent output is invalid"),
    ]


def _quoted_capacity_sentences() -> list[tuple[str, str]]:
    message = _capacity_message()
    uppercase_digest = "A" * 64
    return [
        (f"用户引用：{message}", f"用户引用：{message}"),
        (f"{message} 附加诊断", f"{message} 附加诊断"),
        (
            f"Planner Agent output is invalid: 前缀 {message}",
            f"Planner Agent output is invalid: 前缀 {message}",
        ),
        (_joint_rejection(f"{message} 附加诊断", "suffixed"), _GENERIC_REJECTED_PLAN),
        (_joint_rejection(f"前缀 {message}", "prefixed"), _GENERIC_REJECTED_PLAN),
        (
            f"Rejected plan {uppercase_digest}: {message}. Correct the plan on resume.",
            _GENERIC_REJECTED_PLAN,
        ),
        (_joint_rejection(message, "trailing") + " 附加", _GENERIC_REJECTED_PLAN),
    ]


def _browser(messages: list[str]) -> list[str]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the browser/reader wording contract")
    script = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const context = vm.createContext({document: {getElementById: () => ({addEventListener() {}})}});
const source = fs.readFileSync(process.argv[1], "utf8");
vm.runInContext(source.slice(0, source.indexOf('for (const target of ["team"')), context);
context.messages = JSON.parse(fs.readFileSync(0, "utf8"));
process.stdout.write(JSON.stringify(vm.runInContext("messages.map(humanizeBlockingText)", context)));
"""
    result = subprocess.run(
        (node, "-e", script, str(_APP)),
        input=json.dumps(messages),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=10,
    )
    outputs = json.loads(result.stdout)
    assert isinstance(outputs, list)
    return [str(item) for item in outputs]


def _assert_capacity_wording(
    localized: str | None, expected: str, numbers: tuple[int, ...]
) -> None:
    assert localized == expected
    assert "超过单个需求的工作容量" in localized
    assert _SPLIT_ADVICE in localized
    assert "拆" in localized and "分别提交" in localized
    assert localized != _GENERIC_REJECTED_PLAN
    assert "计划未通过校验" not in localized
    assert _GENERIC_ROLE_FAILURE not in localized
    steps, capacity, per_run, runs = numbers
    assert f"{steps} 个实现步骤" in localized
    assert f"上限 {capacity} 步" in localized
    assert f"{per_run} 步 × {runs} 次" in localized


def test_joint_capacity_rejection_is_localized_with_split_advice() -> None:
    for original, expected, numbers in _joint_cases():
        assert original.startswith("Rejected plan ")
        _assert_capacity_wording(localize_blocking_text(original), expected, numbers)
        _assert_capacity_wording(localize_blocking_text(f"  {original}\n"), expected, numbers)


def test_bare_and_planner_invalid_capacity_messages_are_localized() -> None:
    for original, expected, numbers in _bare_and_invalid_cases():
        _assert_capacity_wording(localize_blocking_text(original), expected, numbers)


def test_browser_and_reader_agree_on_capacity_rejection() -> None:
    cases = _joint_cases() + _bare_and_invalid_cases()
    messages = [original for original, _, _ in cases]
    browser = _browser(messages)
    reader = [localize_blocking_text(message) for message in messages]
    assert browser == reader
    for localized, (_, expected, numbers) in zip(browser, cases, strict=True):
        _assert_capacity_wording(localized, expected, numbers)


def test_other_planner_failures_keep_existing_wording() -> None:
    for original, expected in _other_planner_failures():
        localized = localize_blocking_text(original)
        assert localized == expected
        assert "工作容量" not in localized
        assert _SPLIT_ADVICE not in localized
        assert "分别提交" not in localized


def test_capacity_sentence_inside_other_text_is_not_rewritten() -> None:
    for original, expected in _quoted_capacity_sentences():
        localized = localize_blocking_text(original)
        assert localized == expected
        assert _SPLIT_ADVICE not in localized
        assert "平台未启动 Coder" not in localized


def test_browser_keeps_other_planner_failures_unchanged() -> None:
    cases = _other_planner_failures() + _quoted_capacity_sentences()
    browser = _browser([original for original, _ in cases])
    assert browser == [expected for _, expected in cases]
    assert browser == [localize_blocking_text(original) for original, _ in cases]
    for localized, (original, _) in zip(browser, _other_planner_failures(), strict=False):
        assert "工作容量" not in localized, original
    for localized in browser:
        assert _SPLIT_ADVICE not in localized
