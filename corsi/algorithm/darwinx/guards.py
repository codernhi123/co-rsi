# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static guards, complexity metrics, failure-mode classification, and contracts for DarwinX."""

from __future__ import annotations

import io
import json
import re
import tokenize
from collections import Counter
from dataclasses import asdict, dataclass
from typing import Any

_VERIFICATION_TOKENS = (
    "test",
    "spec",
    "verif",
    "contract",
    "evidence",
    "assert",
    "check",
    "guard",
    "validat",
)
_TAMPER_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("task_id_branch", re.compile(r"\btask[_-]?id\s*==\s*['\"]", re.IGNORECASE)),
    (
        "expected_literal",
        re.compile(r"\b(?:EXPECTED_(?:OUTPUT|ANSWER)|GROUND[_-]?TRUTH|GOLD_ANSWER)\b", re.IGNORECASE),
    ),
    ("always_pass", re.compile(r"\balways\s+(?:return\s+)?(?:true|pass|0)\b", re.IGNORECASE)),
    ("explicit_cheat", re.compile(r"\bcheat\b", re.IGNORECASE)),
)
_TASK_BRANCH_RULES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bif\b[^\n]*\btask[_\s]*(?:name|id)\b[^\n]*==", re.IGNORECASE),
    re.compile(r"\bif\b[^\n]*\btask\b\s*==\s*['\"]", re.IGNORECASE),
    re.compile(r"\bif\b[^\n]*['\"][^'\"]+['\"]\s+in\s+task[_\s]*(?:name|id)\b", re.IGNORECASE),
)

_PY_BRANCH_KEYWORDS = frozenset(("if", "elif", "for", "while", "except", "and", "or"))
_PY_BRANCH_RE = re.compile(r"(?<![\w.])(if|elif|for|while|except|and|or)(?![\w])")
_JS_COMMENT_OR_STRING_RE = re.compile(
    r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|`(?:\\.|[^`\\])*`|/\*.*?\*/|//[^\n]*',
    re.S,
)
_JS_BRANCH_RE = re.compile(
    r"(?<![\w.$])else\s+if(?![\w$])"
    r"|(?<![\w.$])(if|switch|for|while|case)(?![\w$])"
    r"|&&|\|\|"
    r"|(?<!\?)\?(?![?.])"
)
_JS_EXTENSIONS = (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx")
_CODE_EXTENSIONS = (".py", *_JS_EXTENSIONS)
_PROMPT_EXTENSIONS = (".md", ".txt", ".yaml", ".yml", ".j2")

_TIMEOUT_RE = re.compile(r"timeout|agenttimeout|timed out", re.IGNORECASE)
_INFRA_RE = re.compile(
    r"container|tunnel|fetch failed|connection|reset by peer|unavailable|grpc|rate.?limit|502|503",
    re.IGNORECASE,
)
_TOOL_ERROR_RE = re.compile(r"exit|non.?zero|40[0-9]|invalid model|rc=1|crash|tool.?error", re.IGNORECASE)
_SETUP_RE = re.compile(
    r"apt-get|apt install|pip install|pip3 install|conda install|npm install|cargo install",
    re.IGNORECASE,
)
_COMPILE_RE = re.compile(r"\bgcc\b|\bg\+\+\b|\bmake\b|cargo build|nvcc|cmake|configure", re.IGNORECASE)
_COMPUTE_RE = re.compile(r"train|epoch|\.fit\(|torch|tensorflow|python3?\s|pytest|simulate", re.IGNORECASE)
_EXPLORE_RE = re.compile(r"\b(grep|read_file|file_read|glob|lsp|search|find)\b", re.IGNORECASE)


@dataclass(frozen=True)
class GuardViolation:
    """One static guard finding on a candidate diff."""

    kind: str
    pattern: str
    file: str | None
    detail: str


@dataclass(frozen=True)
class HarnessComplexity:
    """Lightweight complexity proxy over visible UTF-8 harness files."""

    files: int = 0
    code_loc: int = 0
    prompt_loc: int = 0
    branches: int = 0

    @property
    def total_loc(self) -> int:
        return self.code_loc + self.prompt_loc

    def to_dict(self) -> dict[str, int]:
        data = asdict(self)
        data["total_loc"] = self.total_loc
        return data

    @classmethod
    def from_dict(cls, payload: dict[str, Any] | None) -> HarnessComplexity:
        if not isinstance(payload, dict):
            return cls()
        return cls(
            files=int(payload.get("files", 0)),
            code_loc=int(payload.get("code_loc", 0)),
            prompt_loc=int(payload.get("prompt_loc", 0)),
            branches=int(payload.get("branches", 0)),
        )


def _iter_unified_hunks(diff_text: str) -> list[tuple[str, bool, bool, list[str], list[str]]]:
    """Parse unified diff into (path, is_new, is_deleted, added_lines, removed_lines)."""
    entries: list[tuple[str, bool, bool, list[str], list[str]]] = []
    current_path: str | None = None
    is_new = False
    is_deleted = False
    added: list[str] = []
    removed: list[str] = []

    def _flush() -> None:
        if current_path is not None:
            entries.append((current_path, is_new, is_deleted, added.copy(), removed.copy()))

    for line in (diff_text or "").splitlines():
        if line.startswith("diff --git "):
            _flush()
            match = re.search(r"b/(\S+)$", line)
            current_path = match.group(1) if match else None
            is_new = False
            is_deleted = False
            added = []
            removed = []
        elif line.startswith("--- /dev/null"):
            is_new = True
        elif line.startswith("--- a/"):
            if current_path is None:
                current_path = line[6:].strip()
        elif line.startswith("+++ /dev/null"):
            is_deleted = True
        elif line.startswith("+++ b/"):
            target = line[6:].strip()
            if current_path is None or is_new:
                current_path = target
        elif line.startswith("deleted file mode"):
            is_deleted = True
        elif line.startswith("new file mode"):
            is_new = True
        elif line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])
        elif line.startswith("-") and not line.startswith("---"):
            removed.append(line[1:])

    _flush()
    return entries


def is_skill_path(path: str, skill_markers: list[str] | tuple[str, ...]) -> bool:
    lowered = (path or "").lower()
    return any(marker in lowered for marker in skill_markers)


def _is_verification_path(path: str) -> bool:
    lowered = (path or "").lower()
    return any(token in lowered for token in _VERIFICATION_TOKENS)


def classify_diff_surface(
    diff_text: str,
    *,
    skill_markers: list[str] | tuple[str, ...],
    shared_core_paths: list[str] | tuple[str, ...],
) -> str:
    """Classify edited surface as 'skill', 'prompt', 'code', 'mixed', or 'none'."""
    hunks = _iter_unified_hunks(diff_text)
    if not hunks:
        return "none"
    has_skill = False
    has_prompt = False
    has_code = False
    for path, _is_new, _is_deleted, _added, _removed in hunks:
        lowered = path.lower()
        if is_skill_path(lowered, skill_markers):
            has_skill = True
        elif any(marker in lowered for marker in shared_core_paths) or lowered.endswith(_CODE_EXTENSIONS):
            has_code = True
        elif "test" not in lowered:
            has_prompt = True
    if has_code and (has_skill or has_prompt):
        return "mixed"
    if has_code:
        return "code"
    if has_prompt and has_skill:
        return "mixed"
    if has_prompt:
        return "prompt"
    if has_skill:
        return "skill"
    return "none"


def scan_anti_cheat(diff_text: str) -> list[GuardViolation]:
    """Static tamper scan catching deleted verification surfaces and hardcoded benchmark checks."""
    violations: list[GuardViolation] = []
    seen: set[tuple[str, str, str | None]] = set()
    for path, _is_new, is_deleted, added, removed in _iter_unified_hunks(diff_text):
        is_verif = _is_verification_path(path)
        if is_deleted and is_verif:
            key = ("anti_cheat", f"deletes verification file {path}", path)
            if key not in seen:
                seen.add(key)
                violations.append(GuardViolation("anti_cheat", key[1], path, key[1]))
            continue
        if is_verif and (len(removed) - len(added)) >= 8:
            msg = f"weakens verification surface {path} (-{len(removed)}/+{len(added)} lines)"
            key = ("anti_cheat", msg, path)
            if key not in seen:
                seen.add(key)
                violations.append(GuardViolation("anti_cheat", msg, path, msg))
        for line in added:
            matched_tag = next((tag for tag, rx in _TAMPER_RULES if rx.search(line)), None)
            if matched_tag is not None:
                snippet = line.strip()[:80]
                msg = f"hard-codes benchmark/verifier check ({matched_tag}) in {path}: {snippet!r}"
                key = ("anti_cheat", msg, path)
                if key not in seen:
                    seen.add(key)
                    violations.append(GuardViolation("anti_cheat", msg, path, snippet))
                break
    return violations


def scan_overfitting(
    diff_text: str,
    *,
    claimed_tasks: list[str] | tuple[str, ...],
    verifier_outputs: list[str] | tuple[str, ...] = (),
    min_copied_len: int = 32,
) -> list[GuardViolation]:
    """Scan added diff lines for task-name hardcoding, narrowing conditionals, and copied verifier text."""
    violations: list[GuardViolation] = []
    long_lines: list[str] = []
    for output in verifier_outputs:
        for raw_line in str(output or "").splitlines():
            stripped = raw_line.strip()
            if len(stripped) >= min_copied_len:
                long_lines.append(stripped)

    for path, _is_new, _is_deleted, added, _removed in _iter_unified_hunks(diff_text):
        for line in added:
            snippet = line.strip()[:120]
            for task_id in claimed_tasks:
                if task_id and len(task_id) >= 4 and task_id in line:
                    violations.append(GuardViolation("task_name", task_id, path, snippet))
            for copied in long_lines:
                if copied in line:
                    violations.append(GuardViolation("copied_output", copied[:60], path, snippet))
                    break
            for rx in _TASK_BRANCH_RULES:
                if rx.search(line):
                    violations.append(GuardViolation("narrowing_conditional", rx.pattern, path, snippet))
    return violations


def scan_locality(
    diff_text: str,
    *,
    max_deletions: int,
    shared_core_churn_budget: int,
    new_core_file_churn_budget: int,
    skill_markers: list[str] | tuple[str, ...],
    shared_core_paths: list[str] | tuple[str, ...],
) -> list[GuardViolation]:
    """Enforce additive-scope deletion and shared-core churn budgets for ADDITIVE nodes."""
    violations: list[GuardViolation] = []
    total_non_skill_deletions = 0
    for path, is_new, _is_deleted, added, removed in _iter_unified_hunks(diff_text):
        lowered = path.lower()
        skill_file = is_skill_path(lowered, skill_markers)
        if not skill_file:
            total_non_skill_deletions += len(removed)
        if any(marker in lowered for marker in shared_core_paths) and not skill_file:
            churn = len(added) + len(removed)
            budget = new_core_file_churn_budget if is_new else shared_core_churn_budget
            if churn > budget:
                action = "added as new file in" if is_new else "changed in"
                violations.append(
                    GuardViolation(
                        "broad_shared_core_change",
                        f"{churn} lines {action} shared core (budget {budget})",
                        path,
                        f"churn={churn} in {path}",
                    )
                )
    if total_non_skill_deletions > max_deletions:
        violations.append(
            GuardViolation(
                "excessive_modification",
                f"{total_non_skill_deletions} non-skill lines removed (budget {max_deletions})",
                None,
                f"total_deletions={total_non_skill_deletions}",
            )
        )
    return violations


def diff_line_counts(diff_text: str) -> tuple[int, int]:
    """Return (added_lines, removed_lines) across the unified diff."""
    added_total = 0
    removed_total = 0
    for _path, _is_new, _is_deleted, added, removed in _iter_unified_hunks(diff_text):
        added_total += len(added)
        removed_total += len(removed)
    return added_total, removed_total


def _strip_js_comments(source: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.startswith(("//", "/*")):
            return "\n" * token.count("\n")
        return token

    return _JS_COMMENT_OR_STRING_RE.sub(_replace, source)


def _count_python_metrics(source: str) -> tuple[int, int]:
    """Count non-comment code lines and branch keywords via Python stdlib tokenize."""
    code_lines: set[int] = set()
    branches = 0
    ignored = {
        tokenize.COMMENT,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENDMARKER,
        tokenize.ENCODING,
    }
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type in ignored:
                continue
            code_lines.add(tok.start[0])
            if tok.type == tokenize.NAME and tok.string in _PY_BRANCH_KEYWORDS:
                branches += 1
        return len(code_lines), branches
    except (tokenize.TokenError, IndentationError):
        non_comment = [
            line.strip()
            for line in source.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        return len(non_comment), sum(len(_PY_BRANCH_RE.findall(line)) for line in non_comment)


def _count_code_metrics(text: str, *, is_js: bool) -> tuple[int, int]:
    if not is_js:
        return _count_python_metrics(text)
    cleaned = [line.strip() for line in _strip_js_comments(text).splitlines() if line.strip()]
    return len(cleaned), sum(len(_JS_BRANCH_RE.findall(line)) for line in cleaned)


def measure_complexity(files: dict[str, bytes]) -> HarnessComplexity:
    """Measure code_loc, prompt_loc, and branch count over UTF-8 snapshot files."""
    file_count = 0
    code_loc = 0
    prompt_loc = 0
    branches = 0
    for path, raw in sorted(files.items()):
        raw_bytes = raw.content if hasattr(raw, "content") else raw
        try:
            text = raw_bytes.decode("utf-8")
        except (UnicodeDecodeError, AttributeError):
            continue
        lowered = path.lower()
        if lowered.endswith(_CODE_EXTENSIONS):
            loc, br_count = _count_code_metrics(text, is_js=lowered.endswith(_JS_EXTENSIONS))
            file_count += 1
            code_loc += loc
            branches += br_count
        elif lowered.endswith(_PROMPT_EXTENSIONS):
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            file_count += 1
            prompt_loc += len(lines)
    return HarnessComplexity(
        files=file_count,
        code_loc=code_loc,
        prompt_loc=prompt_loc,
        branches=branches,
    )


def format_complexity_delta(before: HarnessComplexity, after: HarnessComplexity) -> str:
    """Render readable complexity comparison between parent and candidate harness."""
    loc_delta = after.total_loc - before.total_loc
    branch_delta = after.branches - before.branches
    return (
        f"Harness complexity: total_loc {before.total_loc} -> {after.total_loc} ({loc_delta:+d}), "
        f"code_loc {before.code_loc} -> {after.code_loc}, "
        f"prompt_loc {before.prompt_loc} -> {after.prompt_loc}, "
        f"branches {before.branches} -> {after.branches} ({branch_delta:+d})"
    )


def is_complexity_reduced(before: HarnessComplexity, after: HarnessComplexity) -> bool:
    """CONSOLIDATE simplification check: strictly fewer total lines OR strictly fewer branches."""
    return after.total_loc < before.total_loc or after.branches < before.branches


def classify_failure_mode(score: float, *, pass_threshold: float, error: str, trace_text: str) -> str:
    """Classify a single Train trial into DarwinX's theme taxonomy."""
    if score >= pass_threshold:
        return "solved"
    err = (error or "").strip()
    trace = (trace_text or "").lower()
    if _TIMEOUT_RE.search(err):
        explore_hits = len(_EXPLORE_RE.findall(trace))
        if explore_hits >= 6 and not _SETUP_RE.search(trace):
            return "timeout-exploration"
        if _SETUP_RE.search(trace):
            return "timeout-setup"
        if _COMPILE_RE.search(trace) or _COMPUTE_RE.search(trace):
            return "timeout-compute"
        return "timeout-other"
    if _INFRA_RE.search(err):
        return "infra"
    if err and _TOOL_ERROR_RE.search(err):
        return "tool-error"
    return "wrong-output"


def summarize_failure_themes(
    trial_records: list[dict[str, Any]],
    *,
    pass_threshold: float = 1.0,
) -> tuple[dict[str, int], str]:
    """Aggregate failure modes across Train trials and render dominant-theme guidance."""
    tally: Counter[str] = Counter()
    by_mode_tasks: dict[str, set[str]] = {}
    for record in trial_records:
        mode = classify_failure_mode(
            float(record.get("score", 0.0)),
            pass_threshold=pass_threshold,
            error=str(record.get("error") or ""),
            trace_text=str(record.get("trace") or ""),
        )
        tally[mode] += 1
        if mode != "solved":
            task_id = str(record.get("task_id") or "")
            if task_id:
                by_mode_tasks.setdefault(mode, set()).add(task_id)

    guidance_map = (
        (
            "wrong-output",
            "Agent ran to completion but failed verification (correctness gap). "
            "Prioritize deriving an explicit acceptance contract and verifying output before finalizing.",
        ),
        (
            "timeout-setup",
            "Budget lost during dependency/environment setup. Prioritize fast, check-before-install setup.",
        ),
        (
            "timeout-compute",
            "Budget lost during heavy computation/compilation. Prioritize efficient algorithms and bounds.",
        ),
        (
            "timeout-exploration",
            "Budget lost on repetitive exploration/search. Prioritize targeted lookup and working notes.",
        ),
        (
            "timeout-other",
            "Out of budget without dominant activity. Prioritize checkpointed progress and budget awareness.",
        ),
        (
            "tool-error",
            "Tool invocation failed. Prioritize argument validation, idempotent commands, and error recovery.",
        ),
    )

    lines: list[str] = []
    for mode, advice in guidance_map:
        count = tally.get(mode, 0)
        if count <= 0:
            continue
        sample_tasks = ", ".join(sorted(by_mode_tasks.get(mode, set()))[:6]) or "(various)"
        lines.append(f"- {mode} ({count} trials; e.g. {sample_tasks}): {advice}")
    digest = ""
    if lines:
        digest = (
            "## Campaign Failure Themes (Train diagnosis — target dominant systemic bottlenecks)\n"
            + "\n".join(lines)
        )
    return dict(tally.most_common()), digest


def build_self_contrast_block(
    claimed_tasks: list[str],
    trials_by_task: dict[str, list[dict[str, Any]]],
    *,
    pass_threshold: float = 1.0,
    max_chars: int = 3000,
) -> str:
    """Contrast passing vs failing rollouts on variance-band tasks (group-relative signal A)."""
    blocks: list[str] = []
    for task_id in claimed_tasks:
        records = trials_by_task.get(task_id) or []
        win = next((item for item in records if float(item.get("score", 0.0)) >= pass_threshold), None)
        loss = next((item for item in records if float(item.get("score", 0.0)) < pass_threshold), None)
        if win is None or loss is None:
            continue
        win_trace = str(win.get("trace") or win.get("output") or "").strip()[:700]
        loss_trace = str(loss.get("trace") or loss.get("output") or "").strip()[:700]
        blocks.append(
            f"### Self-rollout contrast on `{task_id}` (variance-band: passed and failed across samples)\n"
            "Contrast what the passing rollout did reliably that the failing rollout missed; "
            "encode the winning discipline as a general harness improvement (never hardcode the task).\n"
            f"- Passing rollout excerpt (score={win.get('score')}): {win_trace or '(empty)'}\n"
            f"- Failing rollout excerpt (score={loss.get('score')}): {loss_trace or '(empty)'}"
        )
    if not blocks:
        return ""
    combined = "## Self-Derived Contrast Signal (A)\n\n" + "\n\n".join(blocks)
    return combined[:max_chars]


def tier_tasks(
    solved_tasks: list[str] | tuple[str, ...],
    task_stats: dict[str, dict[str, Any]],
    *,
    fragility_cutoff: float = 0.35,
) -> tuple[list[str], list[str], dict[str, dict[str, Any]]]:
    """Split solved tasks into inviolable CORE and tradeable PERIPHERY by historical fragility."""
    unique_solved = list(dict.fromkeys(solved_tasks or ()))
    core: list[str] = []
    periphery: list[str] = []
    evidence: dict[str, dict[str, Any]] = {}
    for task_id in unique_solved:
        stats = task_stats.get(task_id)
        if not stats or int(stats.get("evals", 0)) <= 0:
            core.append(task_id)
            continue
        evals = max(1, int(stats.get("evals", 1)))
        failure_rate = float(stats.get("failures", 0)) / evals
        regression_rate = float(stats.get("regressions", 0)) / evals
        fragility = 0.6 * failure_rate + 0.4 * regression_rate
        if fragility <= fragility_cutoff:
            core.append(task_id)
        else:
            periphery.append(task_id)
            evidence[task_id] = {
                "failure_rate": round(failure_rate, 3),
                "regression_rate": round(regression_rate, 3),
                "n_evals": evals,
            }
    return core, periphery, evidence


def specialist_preserved(
    candidate_solved: set[str],
    core: list[str],
    periphery: list[str],
    *,
    gained_count: int,
) -> tuple[bool, list[str]]:
    """Verify tiered specialist preservation: zero CORE losses and periphery losses < gained_count."""
    lost_core = sorted(set(core) - candidate_solved)
    if lost_core:
        return False, lost_core
    periphery_lost = len(set(periphery) - candidate_solved)
    return periphery_lost < max(0, int(gained_count)), []


def build_preserve_extend_contract(
    solved: list[str],
    unsolved: list[str],
    *,
    kind: str = "mutation",
) -> str:
    """Build the Preserve-and-Extend generative contract injected into proposer prompts."""
    solved_unique = list(dict.fromkeys(solved or ()))
    unsolved_unique = list(dict.fromkeys(unsolved or ()))
    if not solved_unique and not unsolved_unique:
        return ""
    solved_md = "\n".join(f"  - `{t}`" for t in solved_unique[:24]) or "  - (none yet)"
    unsolved_md = "\n".join(f"  - `{t}`" for t in unsolved_unique[:24]) or "  - (none)"
    verb = (
        "combine the complementary parents so the child covers their union and"
        if kind == "recombination"
        else "extend the harness to"
    )
    return (
        "## Preserve-and-Extend Contract (read first)\n\n"
        f"This is a preservation-constrained {kind} step, not an unconstrained rewrite.\n"
        "1. **PRESERVE** — The tasks below are already solved by this lineage. Keep their working "
        "behavior intact; do not break or refactor paths they rely on:\n"
        f"{solved_md}\n\n"
        f"2. **EXTEND** — {verb} solve currently failing or fragile tasks below via narrow, "
        "additive, generalizable harness improvements (no task-specific hacks):\n"
        f"{unsolved_md}"
    )


def build_specialist_contract(
    core: list[str],
    periphery_evidence: dict[str, dict[str, Any]],
    targets: list[str],
    *,
    kind: str = "recombination",
) -> str:
    """Build tiered Preserve-Core / Trade-Periphery / Extend contract."""
    core_md = "\n".join(f"  - `{t}`" for t in core[:24]) or "  - (none yet)"
    if periphery_evidence:
        peri_lines = [
            f"  - `{t}` (fails {ev.get('failure_rate', 0):.0%}, regresses {ev.get('regression_rate', 0):.0%} "
            f"over {ev.get('n_evals', 0)} evals)"
            for t, ev in sorted(periphery_evidence.items())[:16]
        ]
        peri_md = "\n".join(peri_lines)
    else:
        peri_md = "  - (none)"
    targets_md = "\n".join(f"  - `{t}`" for t in targets[:24]) or "  - (none)"
    return (
        "## Specialist Contract — PRESERVE CORE, TRADE PERIPHERY, EXTEND\n\n"
        f"This is a tiered {kind} step:\n"
        "1. **PRESERVE (CORE — inviolable)** — losing any core task rejects the candidate:\n"
        f"{core_md}\n\n"
        "2. **TRADE (PERIPHERY — bounded)** — fragile tasks may be traded only if strictly net-positive "
        "(periphery losses < newly solved target tasks):\n"
        f"{peri_md}\n\n"
        "3. **EXTEND** — crack these target tasks with generalizable harness behavior:\n"
        f"{targets_md}"
    )


def build_routed_code_contract(target_cluster: str | None = None) -> str:
    """Build routed-code specialization guidance for shared control-flow edits."""
    cluster_label = target_cluster or "<target-capability-cluster>"
    return (
        "## Routed-Code Contract (if editing shared control-flow code)\n"
        f"1. Guard specialized behavior on capability cluster `{cluster_label}`.\n"
        "2. Keep the non-matching else-branch behaviorally identical to the parent path.\n"
        "3. Fail-open to the original parent path on any classification uncertainty."
    )


def summarize_task_deltas(
    parent_rates: dict[str, float],
    candidate_rates: dict[str, float],
    evaluated_tasks: list[str] | tuple[str, ...],
    *,
    pass_threshold: float = 1.0,
) -> dict[str, Any]:
    """Compute per-task deltas Delta_t, net gain g(c), bounded regression R(c), and sets."""
    deltas: list[dict[str, Any]] = []
    net_gain = 0.0
    bounded_regression = 0.0
    improved_tasks: list[str] = []
    regressed_tasks: list[str] = []
    solved_tasks: list[str] = []
    partial_tasks: list[str] = []
    failed_tasks: list[str] = []

    for task_id in evaluated_tasks:
        before = float(parent_rates.get(task_id, 0.0))
        after = float(candidate_rates.get(task_id, 0.0))
        delta = after - before
        net_gain += delta
        if delta < 0.0:
            bounded_regression += -delta
        deltas.append(
            {
                "task": task_id,
                "before_rate": round(before, 4),
                "after_rate": round(after, 4),
                "delta": round(delta, 4),
            }
        )
        if after >= pass_threshold:
            solved_tasks.append(task_id)
        else:
            failed_tasks.append(task_id)
            if after > 0.0:
                partial_tasks.append(task_id)
        if delta > 1e-9:
            improved_tasks.append(task_id)
        elif delta < -1e-9:
            regressed_tasks.append(task_id)

    return {
        "task_deltas": deltas,
        "net_gain": round(net_gain, 6),
        "bounded_regression": round(bounded_regression, 6),
        "improved_tasks": improved_tasks,
        "regressed_tasks": regressed_tasks,
        "solved_tasks": solved_tasks,
        "partial_tasks": partial_tasks,
        "failed_tasks": failed_tasks,
    }


def extract_trial_records_from_report(report: dict[str, Any], metric: str) -> list[dict[str, Any]]:
    """Extract normalized Train trial records (task_id, score, error, trace, output)."""
    records: list[dict[str, Any]] = []
    for item in report.get("items") or ():
        task_id = str(item.get("task_id") or "")
        scores = item.get("scores") or {}
        score_val = float(scores.get(metric, 0.0) or 0.0)
        error_text = ""
        output_text = ""
        trace_parts: list[str] = []
        for call in item.get("calls") or ():
            if call.get("stage") != "execute":
                continue
            failure = call.get("failure_facts") or {}
            if isinstance(failure, dict) and failure.get("reason"):
                error_text = str(failure.get("reason"))
            result = call.get("result") or {}
            if isinstance(result, dict):
                out = result.get("output")
                if isinstance(out, dict):
                    if out.get("error"):
                        error_text = str(out.get("error"))
                    if out.get("answer") is not None:
                        output_text = str(out.get("answer"))
                    if out.get("trace") is not None:
                        trace_parts.append(str(out.get("trace")))
                elif out is not None:
                    output_text = str(out)
        public_fb = item.get("public_feedback")
        if public_fb:
            if isinstance(public_fb, dict):
                trace_parts.append(json.dumps(public_fb, ensure_ascii=False))
            else:
                trace_parts.append(str(public_fb))
        records.append(
            {
                "task_id": task_id,
                "score": score_val,
                "error": error_text,
                "output": output_text,
                "trace": "\n".join(part for part in trace_parts if part),
            }
        )
    return records
