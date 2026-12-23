"""GPQA multiple-choice benchmark adapter with private answers and strict parsing."""

import json
import re
from pathlib import Path

from corsi.adapters.benchmark.gpqa import data
from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import AdapterError, Task, accuracy, metric, prepared_benchmark
from corsi.substrate.configuration import fields, text
from corsi.substrate.json_io import load_json_strict

_CHOICES = frozenset(("A", "B", "C", "D"))
_ROW_KEYS = frozenset(("task_id", "prompt", "answer"))
_HEADING_RE = re.compile(r"^#{1,6}\s+")
_STRUCTURAL_PREFIX_RE = re.compile(r"^(?:>\s*|#{1,6}\s+|(?:[-*+]|\d+[.)])\s+)+")
_BARE_CHOICE_RE = re.compile(r"^(?:\(([A-Da-d])\)|([A-Da-d]))\.?$")
_FINAL_ANSWER_PREFIX_RE = re.compile(
    r"^(?:(?:\*\*|__)\s*final\s+answer(?:\s*:\s*(?:\*\*|__)|\s*(?:\*\*|__)\s*:)|final\s+answer\s*:)\s*",
    re.IGNORECASE,
)
_FA_COLON = r"final\s+answer\s*(?:(?:\*{1,3}|_{1,3}|`)?\s*:|:\s*(?:\*{1,3}|_{1,3}|`)?)"
_DECLARED_FINAL_ANSWER_RE = re.compile(rf"^(?:\*{{1,3}}|_{{1,3}}|`)?\s*{_FA_COLON}", re.IGNORECASE)
_INLINE_FINAL_ANSWER_RE = re.compile(
    rf"(?<![\"'])\b{_FA_COLON}\s*(?:\*{{1,3}}|_{{1,3}}|`|\$|"
    rf"\\(?:boxed|fbox|text|mathrm|textbf|mathbf)\s*\{{)?\s*(?:$|\(?[A-Da-d]\b)",
    re.IGNORECASE,
)
_LATEX_BOX_RE = re.compile(r"^\\(?:boxed|fbox|text|mathrm|textbf|mathbf)\s*\{")
_EXPLICIT_BOX_RE = re.compile(r"\\(?:boxed|fbox)\b")


def _safe_error_detail(exc: BaseException) -> str:
    if isinstance(exc, json.JSONDecodeError):
        return f"JSONDecodeError: {exc.msg}"
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    if isinstance(exc, (KeyError, UnicodeError)):
        return type(exc).__name__
    detail = " ".join(str(exc).splitlines()).strip()
    return detail[:200] if detail else type(exc).__name__


def _find_balanced_close(value: str, start: int) -> int | None:
    depth = 1
    for idx in range(start, len(value)):
        ch = value[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return idx
    return None


def _strip_wrapped_delim(value: str, delims: tuple[str, ...]) -> str:
    for delim in delims:
        width = len(delim)
        if len(value) > 2 * width and value.startswith(delim) and value.endswith(delim):
            end = len(value) - width
            inner = value[width:end].strip()
            if inner and delim not in inner:
                return inner
    return value


def _strip_formatting(value: str) -> str:
    current = _HEADING_RE.sub("", value.strip()).strip()
    for _ in range(8):
        previous = current
        if current.endswith(".") and not current.endswith(".."):
            candidate = current[:-1].strip()
            if candidate:
                current = candidate
        current = _strip_wrapped_delim(current, ("$$", "**", "__", "$", "`", "*"))
        match = _LATEX_BOX_RE.match(current)
        if match:
            start = match.end()
            close_idx = _find_balanced_close(current, start)
            if close_idx is not None and close_idx == len(current) - 1:
                current = current[start:close_idx].strip()
        if current == previous:
            break
    return current


def _parse_choice_token(value: str) -> str | None:
    match = _BARE_CHOICE_RE.fullmatch(_strip_formatting(value))
    return (match.group(1) or match.group(2)).upper() if match else None


_LEAD = re.compile(r"^(?:(?:therefore|thus),?\s+)?(?:(?:my|the)\s+)?", re.IGNORECASE)
_FORMAT_EXAMPLE = re.compile(
    r"^(?:i will\s+)?(?:end with|use the format|follow the form)\s+"
    r"(?:`final answer:\s*[a-d]`|final answer:\s*a,\s*b,\s*c,?\s+or d)\.?$", re.IGNORECASE,
)


def _declaration(line):
    value = _STRUCTURAL_PREFIX_RE.sub("", line).strip().removesuffix(".").strip()
    for _ in range(4):
        value = _LEAD.sub("", value)
        inner = _strip_wrapped_delim(value, ("***", "___", "**", "__", "`", "*"))
        if inner == value:
            break
        value = inner
    match = _FINAL_ANSWER_PREFIX_RE.match(value)
    if match:
        return value[match.end():]
    # Preserve malformed declarations as conflicts even under Markdown list/quote prefixes.
    return value if _DECLARED_FINAL_ANSWER_RE.match(value) else None


def _parse_lines(lines: list[str]) -> list[tuple[str, bool, str | None]]:
    parsed = []
    remaining = iter(lines)
    for line in remaining:
        value = _declaration(line)
        if value is not None:
            while not value:
                continuation = next(remaining, "")
                if not continuation:
                    break
                value = _declaration(continuation)
                if value is None:
                    value = _STRUCTURAL_PREFIX_RE.sub("", continuation)
                    break
            parsed.append((line, True, _parse_choice_token(value)))
        elif _FORMAT_EXAMPLE.fullmatch(line):
            parsed.append((line, False, None))
        elif _INLINE_FINAL_ANSWER_RE.search(line):
            parsed.append((line, True, None))
        else:
            parsed.append((line, False, _parse_choice_token(line)))
    return parsed


def _is_option_heading(line: str) -> bool:
    if _EXPLICIT_BOX_RE.search(line):
        return False
    if _HEADING_RE.match(line):
        return True
    stripped = line[:-1].strip() if line.endswith(".") else line
    return _strip_wrapped_delim(stripped, ("**", "__")) != stripped


def parse_answer(raw_text: str) -> str | None:
    """Strictly parse a final-line A-D choice or 'Final answer: X' (with Markdown/LaTeX)."""
    if not isinstance(raw_text, str):
        return None
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if not lines:
        return None
    parsed = _parse_lines(lines)
    _, _, choice = parsed[-1]
    if choice is None:
        return None
    for idx, (line, earlier_declared, earlier_choice) in enumerate(parsed[:-1]):
        if earlier_choice == choice or (not earlier_declared and earlier_choice is None):
            continue
        if not earlier_declared and _is_option_heading(line):
            _, next_declared, next_choice = parsed[idx + 1]
            if not next_declared and next_choice is None:
                continue
        return None
    return choice


def _validate_row(row: object) -> tuple[str, str, str]:
    if not isinstance(row, dict) or set(row) != _ROW_KEYS:
        raise ValueError("Invalid GPQA row fields")
    task_id = text(row.get("task_id"), "task_id")
    prompt = text(row.get("prompt"), "prompt")
    answer = row.get("answer")
    if not isinstance(answer, str) or answer not in _CHOICES:
        raise ValueError("Invalid GPQA answer choice")
    return task_id, prompt, answer


class GPQA:
    """Prepare and strictly grade GPQA multiple-choice tasks with private answers."""

    metering = "none"
    no_model = True
    accepts_text_answer = True
    retry_safe = True
    grading_timeout = 10
    grader_id = "gpqa:strict-choice-v1"
    metrics = {
        "correct": dict(accuracy("Strict A-D multiple-choice answer matched"), zero_is_failure=True),
        "tokens": metric(
            "Tokens", "Execution token usage", failure_score=0, unit="token",
            direction="minimize", source="observed_execution_tokens", format="integer",
        ),
    }

    @staticmethod
    def resolve_config(config, *, base_dir):
        result = fields(config, {}, required=("manifest",))
        manifest = text(result.get("manifest"), "manifest")
        return dict(manifest=str((Path(base_dir) / manifest).resolve()))

    @staticmethod
    def input_resources(config):
        return [dict(field="manifest", path=config.get("manifest", ""), kind="file")]

    @classmethod
    def implementation_dependencies(cls, config):
        del config
        return (data.verified_splits, parse_answer)

    @classmethod
    def prepare(cls, config, context):
        manifest, splits = data.verified_splits(config.get("manifest"))
        if not isinstance(splits, dict):
            raise ValueError("GPQA splits must be a mapping")
        tasks, answers = [], {}
        for role in ("train", "val", "test"):
            rows = splits.get(role)
            if not isinstance(rows, list):
                raise ValueError("GPQA split rows must be a list")
            for row in rows:
                task_id, prompt, answer = _validate_row(row)
                if task_id in answers:
                    raise ValueError("Duplicate GPQA task_id")
                public = dict(prompt=prompt)
                task = Task(task_id, digest(encode(public)), role, public)
                tasks.append(task.to_record())
                answers[task.task_id] = dict(content_id=task.content_id, split=role, answer=answer)
        private = context.write_json("private/gpqa-answers.json", answers)
        provenance = context.write_json("private/gpqa-provenance.json", manifest)
        return prepared_benchmark(
            tasks=tasks, public_artifacts=[], private_artifacts=[private, provenance], grader_id=cls.grader_id,
            runtime_id=digest(encode([tasks, private, provenance])), metrics=cls.metrics, primary_metric="correct",
            execution={}, grading=dict(answers=private),
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared.get("conditions", {})
        answers = conditions.get("grading", {}).get("answers")
        if conditions.get("grader_id") != cls.grader_id or answers not in prepared.get("private_artifacts", []):
            raise ValueError("GPQA grading conditions changed")
        return cls(context, answers)

    def __init__(self, context, answers):
        self.context = context
        self.answers = answers

    def _load_expected_answer(self, task: Task) -> str:
        raw = self.context.read_artifact(self.answers)
        if digest(raw) != self.answers.get("sha256"):
            raise ValueError("Private answer digest mismatch")
        payload = load_json_strict(raw)
        if not isinstance(payload, dict):
            raise ValueError("Private answer payload must be a JSON object")
        item = payload.get(task.task_id)
        if not isinstance(item, dict):
            raise ValueError("Missing GPQA task answer")
        if item.get("split") != task.split or item.get("content_id") != task.content_id:
            raise ValueError("GPQA task identity mismatch")
        expected = item.get("answer")
        if not isinstance(expected, str) or expected not in _CHOICES:
            raise ValueError("Invalid GPQA reference answer")
        return expected

    def grade(self, task, result, *, timeout):
        del timeout
        if (
            not isinstance(result, dict)
            or result.get("status") != "completed"
            or not isinstance(result.get("answer"), str)
        ):
            raise AdapterError("GPQA requires completed text output", fatal=True)
        try:
            expected = self._load_expected_answer(task)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            msg = f"GPQA private answer artifact invalid or unavailable: {_safe_error_detail(exc)}"
            raise AdapterError(msg, fatal=True) from exc
        parsed = parse_answer(result.get("answer", ""))
        return dict(scores=dict(correct=int(parsed == expected)), artifacts=[])
