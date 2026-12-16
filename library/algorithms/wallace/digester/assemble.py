# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Number cuttable lines of a CleanedRun, parse digester JSON cuts, and assemble exact-quote ⟦ ⟧ digests."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from .cleaner import CleanedRun, Step, _names_test, _short_names, render_run

MIN_CUT_TEXT_CHARS = 1000
_MIN_CUT_CHARS = 300
_WHOLE_TRACEBACKS = 5
_REPORT_LINES = 100
_ERROR_LINES = 10
_PROTECTED_CHARS = 20_000
_WORDS_CHARS = 80
_MAX_NUMBERS = 500_000

_FAILURE = re.compile(
    r"^(?:FAIL|ERROR): |^(?:FAILED|ERROR) |^E {3}|^>\s+\S"
    r"|^\S+:\d+: [\w.]*(?:Error|Exception|Exit|Failure|Interrupt)\b"
    r"|^_{3,} .*\S.* _{3,}\s*$|^={3,} .*(?:FAILURES|ERRORS|short test summary|failed|error).* ={3,}\s*$"
    r"|\.\.\. (?:FAIL|ERROR)\s*$|^\S+::\S.* (?:FAILED|ERROR)(?: +\[ *\d+%\])?\s*$"
    r"|^[A-Z][\w.]*(?:Error|Exception): |^(?:error|fatal)(?:\[[\w-]+\])?: |^Error: "
)
_TRACEBACK = re.compile(r"^[\s|+]*(?:Exception Group )?Traceback \(most recent call last\):")
_RANGE = re.compile(r"^L(\d+)(?:\s*[-–—]\s*L?(\d+))?$")
_FORMAT_BRACKETS = re.compile(r"[⟦⟧⟪⟫]")

Place = tuple[str, str]


@dataclass(frozen=True, slots=True)
class _Text:
    lines: tuple[str, ...]
    numbers: tuple[int | None, ...]


@dataclass(frozen=True, slots=True)
class NumberedRecord:
    run: CleanedRun
    text: str
    texts: dict[Place, _Text]
    count: int
    places: dict[int, Place]
    head: str


@dataclass(frozen=True, slots=True)
class Cut:
    numbers: frozenset[int]
    what: str
    no_signal: bool = False


@dataclass(frozen=True, slots=True)
class Reply:
    cuts: tuple[Cut, ...] = ()
    actions: dict[str, str] = field(default_factory=dict)


class ReplyError(ValueError):
    """Raised when the digester model reply is not valid cut-selection JSON."""


def _cuttable(run: CleanedRun) -> list[tuple[Place, str]]:
    items: list[tuple[Place, str]] = []
    for step in run.steps:
        if step.role != "tool":
            continue
        if len(step.text) + len(step.stderr) < MIN_CUT_TEXT_CHARS:
            continue
        if step.text:
            items.append(((step.step_id, "output"), step.text))
        if step.stderr:
            items.append(((step.step_id, "stderr"), step.stderr))
    if run.test_log is not None and len(run.test_log.text) >= MIN_CUT_TEXT_CHARS:
        items.append((("", "log"), run.test_log.text))
    return items


def _stays(lines: Sequence[str], failing_names: Sequence[str]) -> list[bool]:
    count = len(lines)
    stays = [False] * count
    tracebacks_seen = 0
    protected_chars = 0
    index = 0
    while index < count:
        line = lines[index]
        if _FAILURE.search(line) or (failing_names and _names_test(line, failing_names)):
            stays[index] = True
        if _TRACEBACK.match(line):
            tracebacks_seen += 1
            stays[index] = True
            end = index + 1
            while end < count and (lines[end].startswith(("  ", "\t")) or not lines[end].strip()):
                end += 1
            err_end = min(count, end + _ERROR_LINES)
            if tracebacks_seen <= _WHOLE_TRACEBACKS and protected_chars < _PROTECTED_CHARS:
                limit = min(end, index + _REPORT_LINES)
                for pos in range(index, limit):
                    stays[pos] = True
                    protected_chars += len(lines[pos])
            for pos in range(end, err_end):
                stays[pos] = True
                if not lines[pos].strip():
                    break
            index = max(index + 1, end)
            continue
        index += 1
    return stays


def number_record(run: CleanedRun) -> NumberedRecord:
    """Render a CleanedRun with L0001│ prefixes on lines the digester model may cut."""
    names = _short_names((*run.outcome.failed_fail_to_pass, *run.outcome.failed_pass_to_pass))
    texts: dict[Place, _Text] = {}
    places: dict[int, Place] = {}
    count = 0
    for place, text in _cuttable(run):
        lines = text.split("\n")
        stays = _stays(lines, names)
        if lines and not lines[-1]:
            stays[-1] = True
        numbers: list[int | None] = []
        for keep in stays:
            if keep:
                numbers.append(None)
            else:
                count += 1
                numbers.append(count)
                places[count] = place
        texts[place] = _Text(lines=tuple(lines), numbers=tuple(numbers))
    width = max(4, len(str(count)))

    def shown(place: Place, text: str) -> str:
        numbered = texts.get(place)
        if numbered is None:
            return text
        rendered = []
        for line, num in zip(numbered.lines, numbered.numbers, strict=True):
            rendered.append(line if num is None else f"L{num:0{width}d}│ {line}")
        return "\n".join(rendered)

    full = render_run(run)
    head = full.split("\n\n## Steps", 1)[0]
    lines = [head, "", "## Steps"]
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
                lines.append(shown((step.step_id, "output"), step.text))
            if step.stderr:
                lines.extend(["(stderr)", shown((step.step_id, "stderr"), step.stderr)])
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
        lines.extend(["", f"## The judge's test log ({rules_str})", shown(("", "log"), run.test_log.text)])
    if run.patch:
        lines.extend(["", "## The agent's patch", run.patch.rstrip("\n")])
    return NumberedRecord(run=run, text="\n".join(lines) + "\n", texts=texts, count=count, places=places, head=head)


def _json_object(text: str) -> dict:
    stripped = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", stripped, re.S)
    candidate = fence.group(1) if fence else stripped
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start < 0 or end <= start:
        raise ReplyError("no JSON object found in digester reply")
    stop = end + 1
    try:
        data = json.loads(candidate[start:stop])
    except json.JSONDecodeError as exc:
        raise ReplyError(f"invalid JSON in digester reply: {exc}") from exc
    if not isinstance(data, dict):
        raise ReplyError("digester reply JSON must be an object")
    return data


def _sanitize_words(raw: object) -> str:
    cleaned = " ".join(_FORMAT_BRACKETS.sub("", str(raw or "")).split())
    return cleaned[:_WORDS_CHARS]


def parse_reply(text: str) -> Reply:
    """Parse digester JSON reply into validated Cut entries and tool-action labels."""
    data = _json_object(text)
    cuts: list[Cut] = []
    room = _MAX_NUMBERS
    for key, no_signal in (("cuts", False), ("no_signal", True)):
        items = data.get(key) or []
        if not isinstance(items, list):
            raise ReplyError(f"{key!r} must be a list")
        for item in items:
            if not isinstance(item, dict):
                continue
            spec = str(item.get("lines") or "").strip()
            match = _RANGE.match(spec)
            if match is None:
                continue
            lo = int(match.group(1))
            hi = int(match.group(2)) if match.group(2) else lo
            if hi < lo:
                lo, hi = hi, lo
            span = hi - lo + 1
            if span > room:
                hi = lo + room - 1
            if hi < lo:
                continue
            room -= hi - lo + 1
            what = _sanitize_words(item.get("what")) or "output"
            cuts.append(Cut(numbers=frozenset(range(lo, hi + 1)), what=what, no_signal=no_signal))
    raw_actions = data.get("actions") or {}
    if not isinstance(raw_actions, dict):
        raise ReplyError("'actions' must be an object")
    actions = {}
    for step_id, desc in raw_actions.items():
        clean_id = str(step_id).strip().strip("[]")
        words = _sanitize_words(desc)
        if clean_id and words:
            actions[clean_id] = words
    return Reply(cuts=tuple(cuts), actions=actions)


def _apply_cuts(numbered: _Text, cuts: Sequence[Cut]) -> str:
    label_by_num: dict[int, tuple[str, bool]] = {}
    for cut in cuts:
        for num in cut.numbers:
            label_by_num.setdefault(num, (cut.what, cut.no_signal))
    out: list[str] = []
    buf_lines: list[str] = []
    buf_meta: tuple[str, bool] | None = None

    def flush() -> None:
        nonlocal buf_lines, buf_meta
        if not buf_lines or buf_meta is None:
            buf_lines = []
            buf_meta = None
            return
        chars = sum(len(line) + 1 for line in buf_lines)
        if chars < _MIN_CUT_CHARS:
            out.extend(buf_lines)
        else:
            what, no_signal = buf_meta
            if no_signal:
                out.append(f"⟦no clear signal: {what}, {len(buf_lines)} lines, {chars:,} characters⟧")
            else:
                out.append(f"⟦cut: {len(buf_lines)} lines, {chars:,} characters of {what}⟧")
        buf_lines = []
        buf_meta = None

    for line, num in zip(numbered.lines, numbered.numbers, strict=True):
        meta = label_by_num.get(num) if num is not None else None
        if meta is None:
            flush()
            out.append(line)
        else:
            if buf_meta != meta:
                flush()
                buf_meta = meta
            buf_lines.append(line)
    flush()
    return "\n".join(out)


def build_digest(record: NumberedRecord, reply: Reply) -> str:
    """Assemble the exact-quote ⟦ ⟧-tagged digest from a NumberedRecord and Reply."""
    blocks: list[str] = []
    run = record.run
    head_parts = record.head.split("\n\n## The agent's system prompt\n", 1)
    blocks.append(f"⟦Episode outcome⟧\n{head_parts[0].strip()}")
    if len(head_parts) == 2 and head_parts[1].strip():
        blocks.append(f"⟦System prompt⟧\n{head_parts[1].strip()}")

    seen_outputs: dict[str, str] = {}
    steps = run.steps
    index = 0
    total = len(steps)
    while index < total:
        step = steps[index]
        if step.role == "user":
            blocks.append(f"⟦Task · {step.step_id}⟧\n{step.text}")
            index += 1
            continue
        if step.role == "assistant":
            if step.reasoning:
                blocks.append(f"⟦Agent's thinking · {step.step_id}⟧\n{step.reasoning}")
            if step.text:
                blocks.append(f"⟦Agent's reply · {step.step_id}⟧\n{step.text}")
            index += 1
            continue
        # Tool step: fold consecutive identical tool calls & deduplicate recurring long outputs.
        end = index + 1
        while end < total and _same_tool_step(steps[end], step):
            end += 1
        repeat = end - index
        step_range = step.step_id if repeat == 1 else f"{step.step_id}–{steps[end - 1].step_id} ×{repeat}"
        action_desc = reply.actions.get(step.step_id, "")
        suffix = f": {action_desc}" if action_desc else ""
        tool_head = f"⟦Agent's action · {step_range} · {step.tool or 'tool'}{suffix}⟧"
        cmd_body = f"$ {step.command}" if step.command else "(no command)"
        blocks.append(f"{tool_head}\n{cmd_body}")

        out_text = _render_place(record, (step.step_id, "output"), step.text, reply.cuts)
        err_text = _render_place(record, (step.step_id, "stderr"), step.stderr, reply.cuts)
        combined = out_text if not err_text else f"{out_text}\n(stderr)\n{err_text}".strip()
        if combined:
            if len(combined) >= _MIN_CUT_CHARS and combined in seen_outputs:
                body = f"⟦same text as {seen_outputs.get(combined)}⟧"
            else:
                if len(combined) >= _MIN_CUT_CHARS:
                    seen_outputs[combined] = step.step_id
                body = combined
            status = step.status or ("ok" if step.exit_code == 0 else "unknown")
            blocks.append(f"⟦System log · {step_range} · {status}⟧\n{body}")
        index = end

    if run.test_log is not None:
        log_text = _render_place(record, ("", "log"), run.test_log.text, reply.cuts)
        blocks.append(f"⟦Judge's test log⟧\n{log_text}")
    if run.patch:
        blocks.append(f"⟦Agent's patch⟧\n{run.patch.rstrip()}")
    return "\n\n".join(blocks)


def _same_tool_step(left: Step, right: Step) -> bool:
    if left.role != "tool" or right.role != "tool":
        return False
    return left.tool == right.tool and left.command == right.command and left.text == right.text


def _render_place(record: NumberedRecord, place: Place, raw: str, cuts: Sequence[Cut]) -> str:
    numbered = record.texts.get(place)
    if numbered is None:
        return raw
    return _apply_cuts(numbered, cuts)
