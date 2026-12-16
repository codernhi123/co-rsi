# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deterministic trajectory & test-log cleaner for Wallace RSI's digester."""

from __future__ import annotations

import importlib
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from library.algorithms.wallace.surfaces import HarnessSurfaces

_MARK = "⟪{}⟫"
WRAPPER_CUT_NOTE = (
    "the task wrapper is cut: it is the same in every task, so it is shown once, before all the digests"
)
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_KEEP_LINE = re.compile(
    r"(?i)error|fail|exception|traceback|assert|panic|fatal|denied|not found|cannot|no such|invalid|refused|timed? ?out"
)
_HASH = re.compile(r"\b[0-9a-fA-F]{7,}\b")
_PATH = re.compile(r"(?:[\w.~-]*/)+[\w.~-]*")
_DIGITS = re.compile(r"\d+")
_CUT_IN_LINE = re.compile(r"\.\.\.\[truncated \d+ chars\]|\.\.\. \d+ characters omitted \.\.\.")
_READ_PROGRAMS = frozenset(
    {"cat", "head", "tail", "less", "more", "nl", "wc", "ls", "find", "grep", "egrep", "fgrep", "rg", "sed", "awk"}
)
_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>\n?", re.S)
_ACTIVE_SKILL = re.compile(r"^# Active Skill: (.+)$", re.M)


@dataclass(frozen=True, slots=True)
class CleanedLog:
    text: str
    rules: tuple[str, ...]
    kept_whole: bool
    original_chars: int


@dataclass(frozen=True, slots=True)
class Step:
    step_id: str
    role: str
    text: str = ""
    reasoning: str = ""
    calls: tuple[str, ...] = ()
    tool: str = ""
    command: str = ""
    options: str = ""
    stderr: str = ""
    exit_code: int | None = None
    status: str = ""
    note: str = ""


@dataclass(frozen=True, slots=True)
class RunOutcome:
    task_id: str
    resolved: bool | None
    score: float | None
    reason: str
    result_type: str
    termination_reason: str = ""
    iterations_used: int | None = None
    hit_step_limit: bool = False
    output: str = ""
    tests_reported: bool = False
    failed_fail_to_pass: tuple[str, ...] = ()
    failed_pass_to_pass: tuple[str, ...] = ()
    passed_fail_to_pass: int = 0
    passed_pass_to_pass: int = 0
    patch_applied: bool | None = None
    empty_patch: bool | None = None
    changed_files: tuple[str, ...] = ()
    execution_error: str = ""
    method: str = ""
    reference_answer: str = ""


@dataclass(frozen=True, slots=True)
class CleanedRun:
    outcome: RunOutcome
    source: str
    system_prompt: str
    steps: tuple[Step, ...]
    test_log: CleanedLog | None
    test_log_source: str = ""
    patch: str = ""
    notes: tuple[str, ...] = ()
    harness_use: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Wrapper:
    """Lines shared by every task statement at its start and end."""

    prefix: tuple[str, ...] = ()
    suffix: tuple[str, ...] = ()

    def parts(self) -> tuple[tuple[str, str], ...]:
        out: list[tuple[str, str]] = []
        for at, block in (("start", self.prefix), ("end", self.suffix)):
            if any(line.strip() for line in block):
                out.append((at, "\n".join(block).strip("\n")))
        return tuple(out)


class LogRules(Protocol):
    name: str

    def applies(self, lines: Sequence[str]) -> bool: ...
    def test_run(self, lines: Sequence[str]) -> tuple[int, int] | None: ...
    def reports(self, lines: Sequence[str]) -> Sequence[tuple[int, int]]: ...
    def noise(self, lines: Sequence[str]) -> Sequence[str]: ...
    def important(self, line: str) -> bool: ...


_LOG_RULE_ALIASES = {
    "swebench": "library.algorithms.wallace.digester.benchmarks.swebench:LOG_RULES",
}


def load_log_rules(specs: Sequence[str]) -> tuple[LogRules, ...]:
    rules: list[LogRules] = []
    for raw_spec in specs:
        spec = _LOG_RULE_ALIASES.get(str(raw_spec).strip(), str(raw_spec))
        module_name, _, attribute = spec.partition(":")
        if not module_name or not attribute:
            raise ValueError(f"log rules must be named as 'package.module:NAME', not {raw_spec!r}")
        value = getattr(importlib.import_module(module_name), attribute)
        if isinstance(value, (list, tuple)):
            rules.extend(value)
        else:
            rules.append(value)
    return tuple(rules)


def find_wrapper(texts: Sequence[str]) -> Wrapper:
    """Find common leading and trailing lines shared across all task statements."""
    nonempty = [text.replace("\r\n", "\n").split("\n") for text in texts if text.strip()]
    if len(nonempty) < 2:
        return Wrapper()
    first = nonempty[0]
    prefix_len = 0
    min_len = min(len(lines) for lines in nonempty)
    while prefix_len < min_len and all(lines[prefix_len] == first[prefix_len] for lines in nonempty[1:]):
        prefix_len += 1
    suffix_len = 0
    while suffix_len < min_len - prefix_len:
        idx = -1 - suffix_len
        if all(lines[idx] == first[idx] for lines in nonempty[1:]):
            suffix_len += 1
        else:
            break
    prefix = tuple(first[:prefix_len])
    if suffix_len:
        start_suf = len(first) - suffix_len
        suffix = tuple(first[start_suf:])
    else:
        suffix = ()
    return Wrapper(prefix=prefix, suffix=suffix)


def strip_wrapper(text: str, wrapper: Wrapper) -> tuple[str, bool]:
    """Remove shared task wrapper prefix/suffix, replacing each with a counted marker."""
    if not text or (not wrapper.prefix and not wrapper.suffix):
        return text, False
    lines = text.replace("\r\n", "\n").split("\n")
    changed = False
    if wrapper.prefix and tuple(lines[: len(wrapper.prefix)]) == wrapper.prefix:
        drop_n = len(wrapper.prefix)
        lines = [_MARK.format(f"{drop_n} lines of the task wrapper cut, shown once before all the digests")] + lines[
            drop_n:
        ]
        changed = True
    if wrapper.suffix and len(lines) >= len(wrapper.suffix):
        suf_start = len(lines) - len(wrapper.suffix)
        if tuple(lines[suf_start:]) == wrapper.suffix:
            drop_n = len(wrapper.suffix)
            marker = _MARK.format(f"{drop_n} lines of the task wrapper cut, shown once before all the digests")
            lines = [*lines[:suf_start], marker]
            changed = True
    return "\n".join(lines), changed


def _lines(raw: str) -> list[str]:
    cleaned = _ANSI.sub("", raw).replace("\r\n", "\n").replace("\r", "\n")
    return cleaned.split("\n")


def _short_names(test_ids: Sequence[str]) -> tuple[str, ...]:
    names: list[str] = []
    for test_id in test_ids:
        short = test_id.rsplit("::", 1)[-1].rsplit(".", 1)[-1].split("[", 1)[0].strip()
        if len(short) >= 4:
            names.append(short)
    return tuple(dict.fromkeys(names))


def _names_test(line: str, names: Sequence[str]) -> bool:
    return any(name in line for name in names)


def clean_log(
    raw: str,
    *,
    rules: Sequence[LogRules] = (),
    failed_tests: Sequence[str] = (),
    judge_log: bool = True,
) -> CleanedLog:
    """Clean a test log or command output using pluggable LogRules + safety invariants."""
    lines = _lines(raw)
    original_chars = len("\n".join(lines))
    active = [rule for rule in rules if rule.applies(lines)]
    rule_names = tuple(rule.name for rule in active)
    count = len(lines)
    if count == 0:
        return CleanedLog(text="", rules=rule_names, kept_whole=False, original_chars=0)

    # 1. Identify test_run span (judge_log only)
    span_start, span_end = 0, count
    if judge_log:
        for rule in active:
            span = rule.test_run(lines)
            if span is not None:
                span_start, span_end = span
                break

    # 2. Protected failure reports (never altered)
    protected = [False] * count
    for rule in active:
        for begin, end in rule.reports(lines):
            lo = max(0, begin)
            hi = min(count, end)
            for idx in range(lo, hi):
                protected[idx] = True

    # 3. Noise labels from rules & outside-test-run setup/trailer
    reasons = [""] * count
    if judge_log and (span_start > 0 or span_end < count):
        for idx in range(span_start):
            reasons[idx] = "setup lines before the test run"
        for idx in range(span_end, count):
            reasons[idx] = "lines after the test run"
    for rule in active:
        rule_noise = rule.noise(lines)
        for idx, label in enumerate(rule_noise):
            if label and not reasons[idx]:
                reasons[idx] = label

    # 4. Always-kept lines (important, cut markers, trouble words & failing tests inside test_run)
    short_tests = _short_names(failed_tests)
    kept = [False] * count
    anchors = [False] * count
    for idx, line in enumerate(lines):
        in_run = span_start <= idx < span_end
        is_important = any(rule.important(line) for rule in active)
        is_cut = bool(_CUT_IN_LINE.search(line))
        if is_important or is_cut:
            kept[idx] = True
            if in_run and is_important:
                anchors[idx] = True
        elif in_run:
            if _KEEP_LINE.search(line):
                kept[idx] = True
            if short_tests and _names_test(line, short_tests):
                kept[idx] = True
                anchors[idx] = True

    # 5. Keep paragraph context around important/failing-test anchors inside test_run
    for idx, is_anchor in enumerate(anchors):
        if not is_anchor:
            continue
        begin = idx
        while begin > span_start and idx - begin < 60:
            prev = begin - 1
            if not lines[prev].strip() or reasons[prev]:
                break
            begin = prev
        end = idx + 1
        while end < span_end and end - idx <= 20:
            if not lines[end].strip() or reasons[end]:
                break
            end += 1
        for pos in range(begin, end):
            kept[pos] = True

    out = _emit(lines, kept, protected, reasons)
    if not _intact(lines, kept, protected, out):
        return CleanedLog(text="\n".join(lines), rules=rule_names, kept_whole=True, original_chars=original_chars)
    return CleanedLog(text="\n".join(out), rules=rule_names, kept_whole=False, original_chars=original_chars)


def _mask(line: str) -> str:
    return _DIGITS.sub("#", _PATH.sub("P", _HASH.sub("H", line.strip())))


def _inline(line: str) -> str:
    if len(line) < 200 or len(line) > 50_000:
        return line
    parts: list[str] = []
    position = 0
    for match in re.finditer(r"(.{4,80}?)\1{4,}", line):
        size = len(match.group(1))
        copies = (match.end() - match.start()) // size
        keep_end = match.start() + size
        parts.append(line[position:keep_end])
        parts.append(_MARK.format(f"{copies - 1} more copies of it"))
        position = match.start() + copies * size
    parts.append(line[position:])
    return "".join(parts)


def _emit(lines: list[str], kept: list[bool], protected: list[bool], reasons: list[str]) -> list[str]:
    out: list[str] = []
    dropped_kind = ""
    dropped_count = 0

    def flush() -> None:
        nonlocal dropped_kind, dropped_count
        if dropped_count:
            kind = dropped_kind if dropped_count != 1 else re.sub(r"\blines\b", "line", dropped_kind, count=1)
            out.append(_MARK.format(f"{dropped_count} {kind} dropped"))
        dropped_kind = ""
        dropped_count = 0

    def drop(kind: str) -> None:
        nonlocal dropped_kind, dropped_count
        if dropped_kind != kind:
            flush()
            dropped_kind = kind
        dropped_count += 1

    def free(pos: int) -> bool:
        return not kept[pos] and not protected[pos] and not reasons[pos]

    index = 0
    total = len(lines)
    while index < total:
        line = lines[index]
        if kept[index] or protected[index]:
            flush()
            out.append(line)
            index += 1
            continue
        if reasons[index]:
            drop(reasons[index])
            index += 1
            continue
        if line.strip():
            stop = index + 1
            while stop < total and free(stop) and lines[stop] == line:
                stop += 1
            if stop - index >= 3:
                flush()
                out.append(line)
                out.append(_MARK.format(f"{stop - index - 1} identical lines dropped"))
                index = stop
                continue
            key = _mask(line)
            stop = index + 1
            while stop < total and free(stop) and lines[stop].strip() and _mask(lines[stop]) == key:
                stop += 1
            if stop - index >= 8:
                flush()
                marker = _MARK.format(
                    f"{stop - index - 2} lines like these dropped (only numbers, hashes or paths differ)"
                )
                out.extend([line, marker, lines[stop - 1]])
                index = stop
                continue
        flush()
        out.append(_inline(line))
        index += 1
    flush()
    return out


def _intact(lines: list[str], kept: list[bool], protected: list[bool], out: list[str]) -> bool:
    survived = Counter(out)
    required = Counter(line for line, keep in zip(lines, kept, strict=True) if keep)
    for line, needed in required.items():
        if survived.get(line, 0) < needed:
            return False
    position = 0
    index = 0
    total = len(lines)
    while index < total:
        if not protected[index]:
            index += 1
            continue
        end = index
        while end < total and protected[end]:
            end += 1
        block = lines[index:end]
        block_len = len(block)
        try:
            at = out.index(block[0], position)
        except ValueError:
            return False
        stop_at = at + block_len
        while out[at:stop_at] != block:
            try:
                at = out.index(block[0], at + 1)
                stop_at = at + block_len
            except ValueError:
                return False
        position = at + block_len
        index = end
    return True


def _is_read_command(command: str) -> bool:
    parts = [tok for tok in re.split(r"[|;&\n]+", command) if tok.strip()]
    if not parts:
        return False
    for segment in parts:
        words = segment.strip().split()
        if not words:
            continue
        prog = Path(words[0]).name
        if prog not in _READ_PROGRAMS and prog != "cd":
            return False
    return True


def clean_command_output(
    command: str,
    output: str,
    *,
    rules: Sequence[LogRules] = (),
    failed_tests: Sequence[str] = (),
) -> str:
    if not output:
        return ""
    if _is_read_command(command):
        return "\n".join(_lines(output))
    return clean_log(output, rules=rules, failed_tests=failed_tests, judge_log=False).text


def strip_harness_from_run(run: CleanedRun, surfaces: HarnessSurfaces | None) -> CleanedRun:
    """Replace copies of candidate prompt sections and pinned skills inside the trace with sized marks."""
    if surfaces is None:
        return run
    system_prompt = run.system_prompt
    for section in surfaces.prompt_sections:
        body = section.text.strip()
        if body and body in system_prompt:
            mark = _MARK.format(f"harness prompt_section {section.name!r} omitted ({len(body):,} chars)")
            system_prompt = system_prompt.replace(body, mark)

    new_steps: list[Step] = []
    for step in run.steps:
        text = step.text
        if "<system-reminder>" in text:
            def _sub_reminder(match: re.Match[str]) -> str:
                chunk = match.group(0)
                active = _ACTIVE_SKILL.search(chunk)
                if active is not None:
                    name = active.group(1).strip()
                    return _MARK.format(f"pinned skill {name!r} omitted ({len(chunk):,} chars)") + "\n"
                return chunk

            text = _REMINDER.sub(_sub_reminder, text)
        new_steps.append(replace(step, text=text))
    return replace(run, system_prompt=system_prompt, steps=tuple(new_steps))


def render_run(run: CleanedRun) -> str:
    """Render a CleanedRun into the exact text format consumed by assemble.number_record."""
    out = run.outcome
    head = [f"Task: {out.task_id}"]
    verdict = "passed" if out.resolved is True else ("failed" if out.resolved is False else "ungraded")
    score_str = "" if out.score is None else f" (score {out.score})"
    head.append(f"Outcome: {verdict}{score_str}")
    if out.reason:
        head.append(f"Reason: {out.reason}")
    if out.reference_answer:
        head.append(f"Reference answer: {out.reference_answer}")
    if out.method:
        head.append(f"Judge: {out.method}")
    if out.termination_reason:
        head.append(f"Termination: {out.termination_reason}")
    if out.iterations_used is not None:
        head.append(f"Iterations: {out.iterations_used}")
    if out.tests_reported:
        head.append(
            f"Tests: FAIL_TO_PASS passed={out.passed_fail_to_pass} failed={len(out.failed_fail_to_pass)}; "
            f"PASS_TO_PASS passed={out.passed_pass_to_pass} failed={len(out.failed_pass_to_pass)}"
        )
    if out.output:
        head.append(f"Final answer: {out.output}")
    if out.execution_error:
        head.append(f"Execution error: {out.execution_error}")
    for line in run.harness_use:
        head.append(line)
    for note in run.notes:
        head.append(f"Note: {note}")
    if run.system_prompt:
        head.extend(["", "## The agent's system prompt", run.system_prompt])

    lines = ["\n".join(head), "", "## Steps"]
    for step in run.steps:
        lines.append("")
        note = f" · {step.note}" if step.note else ""
        if step.role == "tool":
            status = step.status or ("ok" if step.exit_code == 0 else "unknown")
            lines.append(f"[{step.step_id}] {step.tool or 'tool'} · {status}{note}")
            if step.command:
                lines.append(f"$ {step.command}")
            if step.options:
                lines.append(f"({step.options})")
            if step.text:
                lines.append(step.text)
            if step.stderr:
                lines.extend(["(stderr)", step.stderr])
        else:
            calls = f" · calls: {', '.join(step.calls)}" if step.calls else ""
            lines.append(f"[{step.step_id}] {step.role}{calls}{note}")
            if step.reasoning:
                lines.extend(["(thinking)", step.reasoning])
            if step.text:
                if step.reasoning:
                    lines.append("(reply)")
                lines.append(step.text)
    if run.test_log is not None:
        rules_str = ", ".join(run.test_log.rules) or "general"
        lines.extend(["", f"## The judge's test log ({rules_str})", run.test_log.text])
    if run.patch:
        lines.extend(["", "## The agent's patch", run.patch.rstrip("\n")])
    return "\n".join(lines) + "\n"


def format_harness_use(
    *,
    tools_given: Sequence[str],
    tool_steps: Mapping[str, list[str]],
    skills_given: Sequence[str],
    skills_opened: Mapping[str, list[str]],
    skills_pinned: Sequence[str] = (),
) -> tuple[str, ...]:
    """Deterministic ⟦Harness use⟧ lines: tools/skills given vs. actually used."""
    lines: list[str] = []
    if tools_given:
        lines.append(f"Tools given: {', '.join(tools_given)}")
    else:
        lines.append("Tools given: not recorded")
    called_parts: list[str] = []
    for name, steps in sorted(tool_steps.items()):
        if len(steps) <= 4:
            step_desc = ", ".join(steps)
        else:
            step_desc = f"{steps[0]}, {steps[1]}, {steps[2]}, ..., {steps[-1]}"
        called_parts.append(f"{name} ×{len(steps)} ({step_desc})")
    unused_tools = [name for name in tools_given if name not in tool_steps]
    call_line = f"Tool calls: {'; '.join(called_parts) if called_parts else 'none'}"
    if unused_tools:
        call_line = f"{call_line}; never called: {', '.join(unused_tools)}"
    lines.append(call_line)
    if skills_given:
        lines.append(f"Skills given: {', '.join(skills_given)}")
        use_parts = []
        pinned_set = set(skills_pinned)
        for skill in skills_given:
            if skill in pinned_set:
                use_parts.append(f"{skill}: pinned from the start")
            elif skill in skills_opened:
                opened = ", ".join(skills_opened.get(skill, ()))
                use_parts.append(f"{skill}: opened by the agent at {opened}")
            else:
                use_parts.append(f"{skill}: not pinned, and never opened by the agent")
        lines.append(f"Skill use: {'; '.join(use_parts)}")
    return tuple(lines)
