# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The digest, built by code from the cuts a model chose.

The digester model never writes the digest. It reads the cleaned run as ``render_run`` writes it, with a number
such as ``L0042│ `` before each line it may cut: the lines of a long tool output and of a long judge's test log,
but for those that report a failure. It replies with JSON: the numbered stretches to cut, each with a few words
on the kind of text, and a few words on what each command does. Code then writes the digest in the ``⟦ ⟧`` format
the improver reads: every part of the episode under a tag naming where it comes from, copied exactly, but for the
stretches cut, each replaced by one mark with its exact size. Code also folds what it can check itself: tool steps
repeated in a row, and a long output that recurs.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace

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
    r"^(?:FAIL|ERROR): "
    r"|^(?:FAILED|ERROR) "
    r"|^E {3}|^>\s+\S"
    r"|^\S+:\d+: [\w.]*(?:Error|Exception|Exit|Failure|Interrupt)\b"
    r"|^_{3,} .*\S.* _{3,}\s*$"
    r"|^={3,} .*(?:FAILURES|ERRORS|short test summary|failed|error).* ={3,}\s*$"
    r"|^(?:Failed example|Exception raised):\s*$"
    r"|^\s*--- FAIL: |^\s?FAIL\s|^\s*● | panicked at |^test result: FAILED|^test \S+ \.\.\. FAILED$"
    r"|\.\.\. (?:FAIL|ERROR)\s*$"
    r"|^\S+::\S.* (?:FAILED|ERROR)(?: +\[ *\d+%\])?\s*$"
    r"|^[A-Z][\w.]*(?:Error|Exception): "
    r"|^(?:error|fatal)(?:\[[\w-]+\])?: |^Error: |^npm ERR! "
    r"|^During handling of the above exception|^The above exception was the direct cause|^Exception ignored in"
)
_TRACEBACK = re.compile(r"^[\s|+]*(?:Exception Group )?Traceback \(most recent call last\):")
_RECORD = re.compile(
    r"^\s*(?:DEBUG|INFO|WARNING|ERROR|CRITICAL)\b|^\d{4}-\d\d-\d\d[ T]\d\d:\d\d"
    r"|\.\.\. (?:ok|FAIL|ERROR|skipped|expected failure)\b|(?:PASSED|FAILED|SKIPPED|XFAIL|XPASS)\b"
)
_RULER = re.compile(r"^(?:=+|-+|\*+)$")
_UNITTEST_REPORT = re.compile(r"^(?:FAIL|ERROR): \S")
_PYTEST_REPORT = re.compile(r"^_{3,} .*\S.* _{3,}\s*$")
_DOCTEST_REPORT = re.compile(r'^File "[^"]+", line \d+, in \S')
_RAN = re.compile(r"^Ran \d+ tests? in ")
_EQUALS = re.compile(r"^={3,}")
_DASHES = re.compile(r"^-{20,}\s*$")
_CAPTURED = re.compile(r"^-{3,} Captured .* -{3,}\s*$")
_STARS = re.compile(r"^\*{20,}\s*$")
_RANGE = re.compile(r"^L(\d+)(?:\s*[-–—]\s*L?(\d+))?$")
_FORMAT_BRACKETS = re.compile(r"[⟦⟧⟪⟫]")
_SYSTEM_PROMPT_HEADING = "\n\n## The agent's system prompt\n"

Place = tuple[str, str]


@dataclass(frozen=True, slots=True)
class _Text:
    """A text whose lines may be cut: a tool step's output or stderr, or the judge's test log."""

    lines: tuple[str, ...]
    numbers: tuple[int | None, ...]


@dataclass(frozen=True, slots=True)
class NumberedRecord:
    """A cleaned run as the digester model reads it."""

    run: CleanedRun
    text: str
    texts: dict[Place, _Text]
    count: int
    places: dict[int, Place]
    head: str


@dataclass(frozen=True, slots=True)
class Cut:
    """One stretch the model asked to cut: its line numbers and a few words on the kind of text."""

    numbers: frozenset[int]
    what: str
    no_signal: bool = False


@dataclass(frozen=True, slots=True)
class Reply:
    """What the model chose: its cuts in its order, and a few words per action by step id. Empty: nothing cut."""

    cuts: tuple[Cut, ...] = ()
    actions: dict[str, str] = field(default_factory=dict)


class ReplyError(ValueError):
    """The model's reply is not the JSON object the digester's prompt asks for."""


def number_record(run: CleanedRun) -> NumberedRecord:
    """The episode as ``render_run`` writes it, with ``L0001│ ``, ``L0002│ ``... before each line the model may cut."""
    names = _short_names(run.outcome.failed_fail_to_pass + run.outcome.failed_pass_to_pass)
    texts: dict[Place, _Text] = {}
    places: dict[int, Place] = {}
    count = 0
    for place, text in _cuttable(run):
        lines = text.split("\n")
        stays = _stays(lines, names)
        stays[-1] = stays[-1] or not lines[-1]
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
        return "\n".join(
            line if number is None else f"L{number:0{width}d}│ {line}"
            for line, number in zip(numbered.lines, numbered.numbers, strict=True)
        )

    head = _head(run)
    lines = [head, "", "## Steps"]
    for step in run.steps:
        lines.append("")
        note = f" · {step.note}" if step.note else ""
        if step.role == "tool":
            lines.append(f"[{step.step_id}] {step.tool or 'tool'} · {_status(step)}{note}")
            if step.command:
                lines.append(f"$ {step.command}")
            if step.options:
                lines.append(f"({step.options})")
            if step.text:
                lines.append(shown((step.step_id, "output"), step.text))
            if step.stderr:
                lines.extend(["(stderr)", shown((step.step_id, "stderr"), step.stderr)])
            continue
        calls = f" · calls: {', '.join(step.calls)}" if step.calls else ""
        lines.append(f"[{step.step_id}] {step.role}{calls}{note}")
        if step.reasoning:
            lines.extend(["(thinking)", step.reasoning])
        if step.text:
            if step.reasoning:
                lines.append("(reply)")
            lines.append(step.text)
    if run.test_log is not None:
        lines.extend(["", f"## The judge's test log ({_log_details(run)})", shown(("", "log"), run.test_log.text)])
    if run.patch:
        lines.extend(["", "## The agent's patch", run.patch.rstrip("\n")])
    text = "\n".join(lines) + "\n"
    return NumberedRecord(run=run, text=text, texts=texts, count=count, places=places, head=head)


def parse_reply(text: str) -> Reply:
    """The model's reply, read leniently: its JSON object, even in a code fence or after prose."""
    data = _json_object(text)
    cuts: list[Cut] = []
    room = _MAX_NUMBERS
    for key, no_signal in (("cuts", False), ("no_signal", True)):
        items = data.get(key) or []
        if not isinstance(items, list):
            raise ReplyError(f'"{key}" is not a list')
        for item in items:
            numbers = _numbers(item.get("lines"), room) if isinstance(item, dict) else frozenset()
            room -= len(numbers)
            if numbers:
                cuts.append(Cut(numbers=numbers, what=_words(item.get("what")), no_signal=no_signal))
    actions = data.get("actions") or {}
    if not isinstance(actions, dict):
        raise ReplyError('"actions" is not an object')
    words = {str(step_id).strip().strip("[]").strip(): _words(value) for step_id, value in actions.items()}
    return Reply(cuts=tuple(cuts), actions={step_id: value for step_id, value in words.items() if value})


def build_digest(record: NumberedRecord, reply: Reply) -> str:
    """The digest: each part of the episode under its tag, copied exactly but for the stretches ``reply`` cuts."""
    run = record.run
    owner = _owners(record, reply)
    outcome = record.head
    if run.system_prompt:
        cut_end = len(outcome) - len(_SYSTEM_PROMPT_HEADING + run.system_prompt)
        outcome = outcome[:cut_end]
    own_brackets = sum(record.text.count(bracket) for bracket in "⟦⟧")
    if own_brackets:
        outcome += (
            f'\nNote: the episode\'s own text holds "⟦" or "⟧" {own_brackets} times: there they are not tags or marks'
        )
    entries = [_entry("Episode outcome", "", "", outcome)]
    if run.system_prompt:
        entries.append(_entry("Agent's system prompt", "", "", run.system_prompt))
    task = next((step.step_id for step in run.steps if step.role == "user" and step.text), "")
    shown_whole: dict[tuple[str, str], str] = {}
    steps = run.steps
    index = 0
    while index < len(steps):
        step = steps[index]
        index += 1
        if step.role == "user":
            if step.text or step.note:
                kind = "Task" if step.step_id == task else "Message to the agent"
                entries.append(_entry(kind, step.step_id, step.note, step.text))
        elif step.role != "tool":
            if step.reasoning:
                entries.append(_entry("Agent's thinking", step.step_id, step.note, step.reasoning))
            if step.text or (step.note and not step.reasoning):
                entries.append(_entry("Agent's reply", step.step_id, "" if step.reasoning else step.note, step.text))
        else:
            group = [step]
            while True:
                ahead = _next_tool(steps, index)
                if ahead is None or not _same(steps[ahead], step):
                    break
                group.append(steps[ahead])
                index = ahead + 1
            entries.extend(_tool_entries(record, group, reply, owner, shown_whole))
    if run.test_log is not None:
        log = _cut(record.texts.get(("", "log")), run.test_log.text, owner)
        entries.append(_entry("Judge's test log", "", _log_details(run), log))
    if run.patch:
        entries.append(_entry("Agent's patch", "", "", run.patch.rstrip("\n")))
    return "\n".join(entries)


def _head(run: CleanedRun) -> str:
    bare = tuple(replace(step, text="", reasoning="", command="", options="", stderr="", note="") for step in run.steps)
    return render_run(replace(run, steps=bare, test_log=None, patch="")).rpartition("\n\n## Steps\n")[0]


def _cuttable(run: CleanedRun) -> list[tuple[Place, str]]:
    texts: list[tuple[Place, str]] = []
    for step in run.steps:
        if step.role == "tool" and len(step.text) + len(step.stderr) >= MIN_CUT_TEXT_CHARS:
            for part, text in (("output", step.text), ("stderr", step.stderr)):
                if text:
                    texts.append(((step.step_id, part), text))
    if run.test_log is not None and len(run.test_log.text) >= MIN_CUT_TEXT_CHARS:
        texts.append((("", "log"), run.test_log.text))
    return texts


def _stays(lines: Sequence[str], names: tuple[str, ...]) -> list[bool]:
    stays = [bool(_FAILURE.search(line)) or _names_test(line, names) for line in lines]
    in_report = [False] * len(lines)
    bodies: list[tuple[int, Sequence[int]]] = []
    for start, end in _reports(lines):
        for line_idx in range(start, end):
            in_report[line_idx] = True
        bodies.append((start, _body(start, end)))
    loose = 0
    index = 0
    while index < len(lines):
        if not _TRACEBACK.match(lines[index]):
            index += 1
            continue
        error, end = _traceback(lines, index)
        for line_idx in (index, *range(error, end)):
            stays[line_idx] = True
        if not in_report[index]:
            loose += 1
            if loose <= _WHOLE_TRACEBACKS:
                bodies.append((index, _body(index, error)))
        index = max(end, index + 1)
    room = _PROTECTED_CHARS
    for _, body in sorted(bodies, key=lambda item: item[0]):
        size = sum(len(lines[line_idx]) + 1 for line_idx in body if not stays[line_idx])
        if size <= room:
            room -= size
            for line_idx in body:
                stays[line_idx] = True
    return stays


def _body(start: int, end: int) -> Sequence[int]:
    if end - start <= _REPORT_LINES:
        return range(start, end)
    head_end = start + 10
    tail_start = end - (_REPORT_LINES - 10)
    return [*range(start, head_end), *range(tail_start, end)]


def _reports(lines: Sequence[str]) -> list[tuple[int, int]]:
    reports: list[tuple[int, int]] = []
    for start, line in enumerate(lines):
        if _UNITTEST_REPORT.match(line):
            end = start + 1
            while end < len(lines) and not _ends_unittest_report(lines, end):
                end += 1
        elif _PYTEST_REPORT.match(line):
            end = start + 1
            while end < len(lines) and not (
                _PYTEST_REPORT.match(lines[end]) or _EQUALS.match(lines[end]) or _CAPTURED.match(lines[end])
            ):
                end += 1
        elif _DOCTEST_REPORT.match(line) and start + 1 < len(lines) and lines[start + 1] == "Failed example:":
            end = start + 1
            while end < len(lines) and not _STARS.match(lines[end]):
                end += 1
        else:
            continue
        reports.append((start, end))
    return reports


def _ends_unittest_report(lines: Sequence[str], index: int) -> bool:
    line = lines[index]
    ran_next = index + 1 < len(lines) and bool(_RAN.match(lines[index + 1]))
    return bool(_EQUALS.match(line) or _RAN.match(line) or (_DASHES.match(line) and ran_next))


def _traceback(lines: Sequence[str], index: int) -> tuple[int, int]:
    pad = _pad(lines[index])
    error = index + 1
    while error < len(lines) and lines[error].strip() and _pad(lines[error]) > pad:
        error += 1
    end = error
    while end < len(lines) and end - error < _ERROR_LINES and _in_error(lines[end], pad, first=end == error):
        end += 1
    return error, end


def _in_error(line: str, pad: int, *, first: bool) -> bool:
    if not line.strip() or _pad(line) < pad:
        return False
    if _RULER.match(line.strip(" \t|+")) or _TRACEBACK.match(line):
        return False
    return first or not _RECORD.search(line)


def _pad(line: str) -> int:
    return len(line) - len(line.lstrip(" \t|+"))


def _json_object(text: str) -> dict:
    decoder = json.JSONDecoder()
    index = text.find("{")
    while index >= 0:
        try:
            value, _ = decoder.raw_decode(text, index)
        except (ValueError, RecursionError):
            value = None
        if isinstance(value, dict) and value.keys() & {"cuts", "no_signal", "actions"}:
            return value
        index = text.find("{", index + 1)
    raise ReplyError('the reply holds no JSON object with "cuts", "no_signal" or "actions"')


def _numbers(value: object, room: int) -> frozenset[int]:
    specs = value if isinstance(value, list) else [value]
    numbers: set[int] = set()
    for spec in specs:
        if len(numbers) >= room:
            break
        if isinstance(spec, int) and not isinstance(spec, bool):
            numbers.add(spec)
            continue
        if not isinstance(spec, str):
            continue
        for part in spec.split(","):
            match = _RANGE.match(part.strip())
            if match and len(match[0]) < 40 and len(numbers) < room:
                first, last = sorted((int(match[1]), int(match[2] or match[1])))
                numbers.update(range(first, min(last, first + room - len(numbers) - 1) + 1))
    return frozenset(numbers)


def _words(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(_FORMAT_BRACKETS.sub("", value).replace("·", "-").split())
    return text if len(text) <= _WORDS_CHARS else text[:_WORDS_CHARS].rsplit(" ", 1)[0]


def _owners(record: NumberedRecord, reply: Reply) -> dict[int, Cut]:
    owner: dict[int, Cut] = {}
    for cut in reply.cuts:
        place: Place | None = None
        previous = None
        for number in sorted(n for n in cut.numbers if 1 <= n <= record.count):
            if previous is None or number != previous + 1:
                place = record.places.get(number)
            if record.places.get(number) == place:
                owner.setdefault(number, cut)
            previous = number
    return owner


def _next_tool(steps: Sequence[Step], index: int) -> int | None:
    while (
        index < len(steps)
        and steps[index].role == "assistant"
        and not (steps[index].text or steps[index].reasoning or steps[index].note)
    ):
        index += 1
    return index if index < len(steps) and steps[index].role == "tool" else None


def _same(first: Step, second: Step) -> bool:
    fields = ("tool", "command", "options", "text", "stderr", "exit_code", "status", "note")
    return all(getattr(first, name) == getattr(second, name) for name in fields)


def _tool_entries(
    record: NumberedRecord,
    group: list[Step],
    reply: Reply,
    owner: dict[int, Cut],
    shown_whole: dict[tuple[str, str], str],
) -> list[str]:
    step = group[0]
    steps = step.step_id if len(group) == 1 else f"{step.step_id}–{group[-1].step_id}"
    times = f" · ×{len(group)}" if len(group) > 1 else ""
    words = next((reply.actions.get(other.step_id, "") for other in group if other.step_id in reply.actions), "")
    tool = step.tool or "tool"
    command = "\n".join(part for part in (step.command, f"({step.options})" if step.options else "") if part)
    action = _entry("Agent's action", steps, (f"{tool}: {words}" if words else tool) + times, command)
    details = _status(step) + (f" · {step.note}" if step.note else "") + times
    return [action, _entry("System log", steps, details, _log(record, group, owner, shown_whole))]


def _log(
    record: NumberedRecord,
    group: list[Step],
    owner: dict[int, Cut],
    shown_whole: dict[tuple[str, str], str],
) -> str:
    step = group[0]
    key = (step.text, step.stderr)
    if len(step.text) + len(step.stderr) >= MIN_CUT_TEXT_CHARS and key in shown_whole:
        return f"⟦same text as {shown_whole.get(key)}⟧"
    parts: list[str] = []
    for part, text in (("output", step.text), ("stderr", step.stderr)):
        if text:
            numbered = record.texts.get((step.step_id, part))
            copies = [record.texts.get((other.step_id, part)) for other in group]
            if part == "stderr":
                parts.append("(stderr)")
            parts.append(_cut(numbered, text, _in_every_copy(numbered, copies, owner)))
    log = "\n".join(parts)
    if len(step.text) + len(step.stderr) >= MIN_CUT_TEXT_CHARS and log == "\n".join(
        [step.text] * bool(step.text) + ["(stderr)", step.stderr] * bool(step.stderr)
    ):
        shown_whole[key] = step.step_id
    return log


def _in_every_copy(numbered: _Text | None, copies: list[_Text | None], owner: dict[int, Cut]) -> dict[int, Cut]:
    if numbered is None or len(copies) == 1:
        return owner
    kept: dict[int, Cut] = {}
    for index, number in enumerate(numbered.numbers):
        mine = [copy.numbers[index] for copy in copies if copy is not None]
        if number is not None and len(mine) == len(copies) and all(other in owner for other in mine):
            chosen = owner.get(number) or owner.get(mine[0])
            if chosen is not None:
                kept[number] = chosen
    return kept


def _cut(numbered: _Text | None, text: str, owner: dict[int, Cut]) -> str:
    if numbered is None:
        return text
    lines, numbers = numbered.lines, numbered.numbers
    out: list[str] = []
    index = 0
    while index < len(lines):
        cut = owner.get(numbers[index]) if numbers[index] is not None else None
        if cut is None:
            out.append(lines[index])
            index += 1
            continue
        end = index
        while end < len(lines) and numbers[end] is not None and owner.get(numbers[end]) is cut:
            end += 1
        removed = lines[index:end]
        size = len("\n".join(removed))
        if size >= _MIN_CUT_CHARS:
            out.append(_mark(cut, len(removed), size))
        else:
            out.extend(removed)
        index = end
    return "\n".join(out)


def _mark(cut: Cut, lines: int, chars: int) -> str:
    size = f"{lines:,} line{'' if lines == 1 else 's'}, {chars:,} characters"
    if cut.no_signal:
        return f"⟦no clear signal: {cut.what or 'unreadable text'}, {size}⟧"
    return f"⟦cut: {size} of {cut.what or 'output'}⟧"


def _entry(kind: str, steps: str, details: str, body: str) -> str:
    tag = "⟦" + " · ".join(part for part in (kind, steps, details) if part) + "⟧"
    return f"{tag}\n{body}" if body else tag


def _status(step: Step) -> str:
    status = f"exit {step.exit_code}" if step.exit_code is not None else step.status
    if step.status in ("benign", "unknown") and step.exit_code is not None:
        status += f", {step.status}"
    return status


def _log_details(run: CleanedRun) -> str:
    rules = ", ".join(run.test_log.rules) or "no benchmark rules"
    return f"{rules}; {run.test_log_source} log"
