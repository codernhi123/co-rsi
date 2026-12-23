# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pure state machines for ModularRSI: trajectory routing, backlog, proposals, rebase, and gates."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import statistics
from dataclasses import dataclass, field
from typing import Any

import yaml

# ---- Routing buckets (Paper Table 8 & router.py) ----
BUCKET_ALL_PASS_EFFICIENT = "all_pass_efficient"
BUCKET_ALL_PASS_WASTEFUL = "all_pass_wasteful"
BUCKET_MIXED = "mixed"
BUCKET_FIXABLE_FAIL = "fixable_fail"
BUCKET_STUCK_FAIL = "stuck_fail"
BUCKET_INFRA_ONLY = "infra_only"

ANCHOR_BUCKETS = frozenset({BUCKET_ALL_PASS_EFFICIENT, BUCKET_ALL_PASS_WASTEFUL})
DIAGNOSE_BUCKETS = frozenset({BUCKET_MIXED, BUCKET_FIXABLE_FAIL})

# ---- Search lanes & actions (routing.py) ----
LANE_INCUMBENT = "incumbent"
LANE_NOVELTY = "novelty"
LANE_OUT_OF_SCOPE = "out_of_scope"
ACTIVE_LANES = (LANE_INCUMBENT, LANE_NOVELTY)
ALL_LANES = (LANE_INCUMBENT, LANE_NOVELTY, LANE_OUT_OF_SCOPE)

ACTION_MODIFY = "modify"
ACTION_REPLACE = "replace"
ACTION_ADD = "add"
LANE_ALLOWED_ACTIONS: dict[str, frozenset[str]] = {
    LANE_INCUMBENT: frozenset({ACTION_MODIFY, ACTION_REPLACE}),
    LANE_NOVELTY: frozenset({ACTION_ADD}),
    LANE_OUT_OF_SCOPE: frozenset({""}),
}

# ---- Proposal lifecycle states (proposals.py) ----
STATE_OPEN = "open"
STATE_SELECTED = "selected"
STATE_ATTEMPTED = "attempted"
STATE_PROMOTED = "promoted"
STATE_REJECTED_PROPOSAL = "rejected_proposal"
STATE_REJECTED_IMPLEMENTATION = "rejected_implementation"
STATE_SUPERSEDED = "superseded"
STATE_TABOO = "taboo"

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    STATE_OPEN: frozenset({STATE_SELECTED, STATE_REJECTED_PROPOSAL, STATE_SUPERSEDED}),
    STATE_SELECTED: frozenset({STATE_ATTEMPTED, STATE_OPEN, STATE_REJECTED_PROPOSAL}),
    STATE_ATTEMPTED: frozenset(
        {STATE_PROMOTED, STATE_REJECTED_PROPOSAL, STATE_REJECTED_IMPLEMENTATION, STATE_SUPERSEDED}
    ),
    STATE_REJECTED_IMPLEMENTATION: frozenset({STATE_OPEN, STATE_SELECTED, STATE_TABOO, STATE_SUPERSEDED}),
    STATE_REJECTED_PROPOSAL: frozenset({STATE_TABOO, STATE_OPEN}),
    STATE_PROMOTED: frozenset({STATE_SUPERSEDED}),
    STATE_SUPERSEDED: frozenset(),
    STATE_TABOO: frozenset(),
}

# ---- Parse quality markers (trajectory_analysis.py) ----
PARSE_OK = "ok"
PARSE_SALVAGED = "salvaged"
PARSE_FAILED = "failed"

# ---- Infrastructure error classification (online_evo.py) ----
INFRA_ERROR_MARKERS = (
    "AgentTimeoutError",
    "VerifierTimeoutError",
    "ContextLengthExceededError",
    "RateLimitException",
    "SandboxException",
    "TimeoutException",
    "BuildException",
    "timeout",
    "rate_limit",
)

CHANGE_LOCAL_GATES = ("diff_review",)
TREE_WIDE_GATES = ("program_check", "filter", "execution_validation")
ALL_GATES = CHANGE_LOCAL_GATES + TREE_WIDE_GATES


def _extract_steps_and_repeats(calls: list[dict[str, Any]], public_feedback: Any) -> tuple[int, float]:
    """Estimate interaction step count and repeated-action ratio from public Train trace."""
    actions: list[str] = []
    step_count = 0
    if isinstance(public_feedback, dict):
        reported_steps = public_feedback.get("n_episodes") or public_feedback.get("steps")
        if isinstance(reported_steps, int) and reported_steps > 0:
            step_count = reported_steps
        reported_ratio = public_feedback.get("repeated_command_ratio")
        if isinstance(reported_ratio, (int, float)) and not isinstance(reported_ratio, bool):
            return max(step_count, 1), max(0.0, min(1.0, float(reported_ratio)))
        trace = public_feedback.get("trace") or public_feedback.get("events") or ()
        if isinstance(trace, list):
            for entry in trace:
                if isinstance(entry, dict):
                    act = entry.get("action") or entry.get("command") or entry.get("tool") or entry.get("message")
                    if isinstance(act, str) and act.strip():
                        actions.append(act.strip()[:200])
            step_count = max(step_count, len(trace))
    if not step_count and calls:
        step_count = len(calls)
    if len(actions) <= 1:
        return step_count, 0.0
    seen: set[str] = set()
    repeats = 0
    for act in actions:
        if act in seen:
            repeats += 1
        seen.add(act)
    return step_count, repeats / len(actions)


@dataclass
class RolloutObservation:
    """Compact, JSON-serializable summary of one rollout execution on one Train task."""

    task_id: str
    roll_index: int
    snapshot_id: str
    reward: float | None
    status: str
    n_episodes: int = 0
    repeated_action_ratio: float = 0.0
    output_excerpt: str = ""
    feedback_excerpt: str = ""
    error_reason: str = ""
    eval_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "roll_index": self.roll_index,
            "snapshot_id": self.snapshot_id,
            "reward": self.reward,
            "status": self.status,
            "n_episodes": self.n_episodes,
            "repeated_action_ratio": self.repeated_action_ratio,
            "output_excerpt": self.output_excerpt,
            "feedback_excerpt": self.feedback_excerpt,
            "error_reason": self.error_reason,
            "eval_id": self.eval_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RolloutObservation:
        reward = data.get("reward")
        return cls(
            task_id=str(data.get("task_id") or ""),
            roll_index=int(data.get("roll_index") or 0),
            snapshot_id=str(data.get("snapshot_id") or ""),
            reward=None if reward is None else float(reward),
            status=str(data.get("status") or ""),
            n_episodes=int(data.get("n_episodes") or 0),
            repeated_action_ratio=float(data.get("repeated_action_ratio") or 0.0),
            output_excerpt=str(data.get("output_excerpt") or ""),
            feedback_excerpt=str(data.get("feedback_excerpt") or ""),
            error_reason=str(data.get("error_reason") or ""),
            eval_id=str(data.get("eval_id") or ""),
        )

    def render_markdown(
        self,
        *,
        include_reward: bool,
        max_chars: int = 1200,
        pass_threshold: float = 1.0,
        direction: str = "maximize",
    ) -> str:
        """Render trajectory summary; omit and redact all reward/metric signals for reward-blind Diff Review."""
        header = f"### Task `{self.task_id}` (roll {self.roll_index})"
        if include_reward:
            if self.reward is None:
                header += " - NO-SCORE (infra/ungraded)"
            elif is_passing(self, pass_threshold, direction=direction):
                header += f" - PASSED (score={self.reward:g})"
            else:
                header += f" - FAILED (score={self.reward:g})"
        else:
            header += f" - execution status={self.status}"
        stats = [f"episodes={self.n_episodes}", f"repeat_ratio={self.repeated_action_ratio:.2f}"]
        if self.error_reason:
            err_text = self.error_reason if include_reward else _strip_reward_tokens(self.error_reason)
            stats.append(f"error={err_text[:120]}")
        lines = [header, "- " + " | ".join(stats)]
        half = max(200, max_chars // 2)
        if self.output_excerpt:
            out_text = self.output_excerpt if include_reward else _strip_reward_tokens(self.output_excerpt)
            snippet = out_text[:half]
            if len(out_text) > half:
                snippet += "...[truncated]"
            lines.append(f"- output: {snippet}")
        if self.feedback_excerpt:
            fb_text = self.feedback_excerpt if include_reward else _strip_reward_tokens(self.feedback_excerpt)
            snippet = fb_text[:half]
            if len(fb_text) > half:
                snippet += "...[truncated]"
            lines.append(f"- trace_feedback: {snippet}")
        return "\n".join(lines)


_REWARD_OBJ_RE = re.compile(
    r'"?(?:scores|metrics)"?\s*[:=]\s*\{[^}]*\}',
    re.IGNORECASE,
)
_REWARD_KV_RE = re.compile(
    r'"?(?:reward|score|scores|passed|pass_rate|is_correct|correct|f1|exact_match|em|'
    r'accuracy|acc|grade|verdict|metric)"?\s*[:=]\s*[^,}\]\n]+',
    re.IGNORECASE,
)
_REWARD_WORD_RE = re.compile(r"\b(?:PASSED|FAILED)\s*\([^)]*\)", re.IGNORECASE)


def _strip_reward_tokens(text: str) -> str:
    """Remove score, metric, and pass/fail signals for strictly reward-blind Diff Review."""
    redacted = _REWARD_OBJ_RE.sub("[redacted]", text)
    redacted = _REWARD_KV_RE.sub("[redacted]", redacted)
    return _REWARD_WORD_RE.sub("[redacted]", redacted)


def extract_observations_from_report(
    report: dict[str, Any],
    *,
    metric: str,
    direction: str,
    roll_offset: int,
    max_trace_chars: int,
) -> list[RolloutObservation]:
    """Convert one CO-RSI Train EvalReport into RolloutObservation rows."""
    eval_id = str(report.get("evaluation_id") or "")
    snapshot_id = str(report.get("snapshot_id") or "")
    items = list(report.get("items") or ())
    by_task_counter: dict[str, int] = {}
    rows: list[RolloutObservation] = []

    for item in items:
        task_id = str(item.get("task_id") or "")
        local_idx = by_task_counter.get(task_id, 0)
        by_task_counter[task_id] = local_idx + 1
        roll_index = roll_offset + local_idx

        status = str(item.get("status") or "")
        scores = item.get("scores") or {}
        raw_score = scores.get(metric)
        reward: float | None = None
        if status == "graded" and isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
            reward = float(raw_score)

        calls = list(item.get("calls") or ())
        output_text = ""
        error_reason = ""
        if calls:
            last_call = calls[-1]
            res = last_call.get("result")
            if isinstance(res, dict):
                out = res.get("output")
                if isinstance(out, str):
                    output_text = out
                elif out is not None:
                    output_text = json.dumps(out, ensure_ascii=False)
            fail_facts = last_call.get("failure_facts")
            if isinstance(fail_facts, dict) and fail_facts:
                error_reason = str(fail_facts.get("reason") or fail_facts.get("error") or fail_facts)
        elif item.get("output") is not None:
            output_text = str(item.get("output"))

        if not error_reason and status != "graded":
            error_reason = str(item.get("reason") or status)

        public_fb = item.get("public_feedback")
        if isinstance(public_fb, dict):
            feedback_text = json.dumps(public_fb, ensure_ascii=False)
        elif public_fb is not None:
            feedback_text = str(public_fb)
        else:
            feedback_text = ""

        n_episodes, repeat_ratio = _extract_steps_and_repeats(calls, public_fb)
        rows.append(
            RolloutObservation(
                task_id=task_id,
                roll_index=roll_index,
                snapshot_id=snapshot_id,
                reward=reward,
                status=status,
                n_episodes=n_episodes,
                repeated_action_ratio=repeat_ratio,
                output_excerpt=output_text[:max_trace_chars],
                feedback_excerpt=feedback_text[:max_trace_chars],
                error_reason=error_reason[:400],
                eval_id=eval_id,
            )
        )
    return rows


def is_passing(obs: RolloutObservation, pass_threshold: float, *, direction: str = "maximize") -> bool:
    if obs.reward is None:
        return False
    if direction == "minimize":
        return obs.reward <= pass_threshold
    return obs.reward >= pass_threshold


def is_real_failure(obs: RolloutObservation, pass_threshold: float, *, direction: str = "maximize") -> bool:
    if obs.reward is None:
        return False
    if direction == "minimize":
        return obs.reward > pass_threshold
    return obs.reward < pass_threshold


def is_execution_code_break(obs: RolloutObservation) -> tuple[bool, str]:
    """Distinguish harness code break from task failure or transient infra error."""
    if obs.reward is not None:
        return False, ""
    reason_lower = (obs.error_reason or "").lower()
    for marker in INFRA_ERROR_MARKERS:
        if marker.lower() in reason_lower:
            return False, f"{obs.task_id}: infra error ({obs.error_reason[:80]})"
    if obs.status != "graded":
        return True, f"{obs.task_id}: ungraded runtime error ({obs.error_reason or obs.status})"
    return False, ""


@dataclass
class LedgerEntry:
    """Per-task reflection/cooldown history (router.py:LedgerEntry)."""

    task_id: str
    ever_passed: bool = False
    times_reflected: int = 0
    reflections_without_progress: int = 0
    best_progress: float = 0.0
    cooldown_until_epoch: int = -1
    cooldown_cycles: int = 0
    last_bucket: str = ""
    last_epoch: int = -1

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "ever_passed": self.ever_passed,
            "times_reflected": self.times_reflected,
            "reflections_without_progress": self.reflections_without_progress,
            "best_progress": self.best_progress,
            "cooldown_until_epoch": self.cooldown_until_epoch,
            "cooldown_cycles": self.cooldown_cycles,
            "last_bucket": self.last_bucket,
            "last_epoch": self.last_epoch,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LedgerEntry:
        return cls(
            task_id=str(data.get("task_id") or ""),
            ever_passed=bool(data.get("ever_passed", False)),
            times_reflected=int(data.get("times_reflected") or 0),
            reflections_without_progress=int(data.get("reflections_without_progress") or 0),
            best_progress=float(data.get("best_progress") or 0.0),
            cooldown_until_epoch=int(data.get("cooldown_until_epoch", -1)),
            cooldown_cycles=int(data.get("cooldown_cycles") or 0),
            last_bucket=str(data.get("last_bucket") or ""),
            last_epoch=int(data.get("last_epoch", -1)),
        )


@dataclass
class DiagnosisTask:
    """One routed task item sent to Contrastive or Efficiency Analysis."""

    task_id: str
    bucket: str
    fail_obs: RolloutObservation
    pass_obs: RolloutObservation | None = None
    contrast_source: str = "none"  # same_task | trajectory_memory | efficiency | none


@dataclass
class BatchRoutingResult:
    """Bucket assignment and diagnosis work-lists for one batch."""

    buckets: dict[str, list[str]] = field(default_factory=dict)
    contrast_items: list[DiagnosisTask] = field(default_factory=list)
    efficiency_items: list[DiagnosisTask] = field(default_factory=list)
    anchors: list[str] = field(default_factory=list)


class RouterLedger:
    """Per-task attempt ledger with cooldown and window renewal."""

    def __init__(self, entries: dict[str, LedgerEntry] | None = None) -> None:
        self.entries: dict[str, LedgerEntry] = dict(entries or {})

    def get(self, task_id: str) -> LedgerEntry:
        existing = self.entries.get(task_id)
        if existing is not None:
            return existing
        return LedgerEntry(task_id=task_id)

    def _ensure(self, task_id: str) -> LedgerEntry:
        existing = self.entries.get(task_id)
        if existing is None:
            existing = LedgerEntry(task_id=task_id)
            self.entries[task_id] = existing
        return existing

    def record_encounter(self, task_id: str, *, n_pass: int, bucket: str, epoch: int) -> None:
        entry = self._ensure(task_id)
        if n_pass > 0:
            entry.ever_passed = True
            entry.best_progress = 1.0
        entry.last_bucket = bucket
        entry.last_epoch = epoch

    def record_reflection(self, task_id: str, *, made_progress: bool) -> None:
        entry = self._ensure(task_id)
        entry.times_reflected += 1
        if made_progress:
            entry.reflections_without_progress = 0
        else:
            entry.reflections_without_progress += 1

    def start_cooldown(self, task_id: str, *, epoch: int, cooldown_m: int) -> None:
        self._ensure(task_id).cooldown_until_epoch = epoch + cooldown_m

    def renew_window(self, task_id: str) -> None:
        entry = self._ensure(task_id)
        entry.reflections_without_progress = 0
        entry.cooldown_until_epoch = -1
        entry.cooldown_cycles += 1

    def to_dict(self) -> dict[str, dict[str, Any]]:
        return {task_id: entry.to_dict() for task_id, entry in sorted(self.entries.items())}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RouterLedger:
        entries = {
            str(task_id): LedgerEntry.from_dict(row)
            for task_id, row in (data or {}).items()
            if isinstance(row, dict)
        }
        return cls(entries)


def _is_wasteful(
    passing_rolls: list[RolloutObservation],
    *,
    wasteful_episodes: int,
    wasteful_repeat_ratio: float,
) -> bool:
    episodes = [obs.n_episodes for obs in passing_rolls if obs.n_episodes > 0]
    if episodes and statistics.median(episodes) > wasteful_episodes:
        return True
    ratios = [obs.repeated_action_ratio for obs in passing_rolls]
    return bool(ratios) and max(ratios) > wasteful_repeat_ratio


def classify_task_rolls(
    rolls: list[RolloutObservation],
    entry: LedgerEntry,
    *,
    epoch: int,
    pass_threshold: float,
    wasteful_episodes: int,
    wasteful_repeat_ratio: float,
    stuck_n: int,
    direction: str = "maximize",
) -> tuple[str, list[RolloutObservation], list[RolloutObservation]]:
    """Classify one task's K rolls into one of the six ModularRSI routing buckets."""
    passing = [obs for obs in rolls if is_passing(obs, pass_threshold, direction=direction)]
    failing = [obs for obs in rolls if is_real_failure(obs, pass_threshold, direction=direction)]
    if not passing and not failing:
        return BUCKET_INFRA_ONLY, passing, failing
    if not failing:
        wasteful = _is_wasteful(
            passing,
            wasteful_episodes=wasteful_episodes,
            wasteful_repeat_ratio=wasteful_repeat_ratio,
        )
        bucket = BUCKET_ALL_PASS_WASTEFUL if wasteful else BUCKET_ALL_PASS_EFFICIENT
        return bucket, passing, failing
    if passing:
        return BUCKET_MIXED, passing, failing
    if entry.cooldown_until_epoch > epoch:
        return BUCKET_STUCK_FAIL, passing, failing
    if entry.ever_passed:
        return BUCKET_FIXABLE_FAIL, passing, failing
    exhausted = entry.times_reflected >= stuck_n and entry.reflections_without_progress >= stuck_n
    if exhausted:
        return BUCKET_STUCK_FAIL, passing, failing
    return BUCKET_FIXABLE_FAIL, passing, failing


class TrajectoryMemory:
    """Stores historical passing trajectories per task across evolution epochs."""

    def __init__(self, passing_by_task: dict[str, dict[str, Any]] | None = None) -> None:
        self.passing_by_task: dict[str, dict[str, Any]] = dict(passing_by_task or {})

    def record(
        self,
        observations: list[RolloutObservation],
        *,
        pass_threshold: float,
        direction: str = "maximize",
    ) -> None:
        for obs in observations:
            if is_passing(obs, pass_threshold, direction=direction):
                self.passing_by_task[obs.task_id] = obs.to_dict()

    def lookup_pass(self, task_id: str) -> RolloutObservation | None:
        raw = self.passing_by_task.get(task_id)
        if not isinstance(raw, dict):
            return None
        return RolloutObservation.from_dict(raw)

    def to_dict(self) -> dict[str, dict[str, Any]]:
        return dict(self.passing_by_task)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TrajectoryMemory:
        return cls({str(k): dict(v) for k, v in (data or {}).items() if isinstance(v, dict)})


def route_batch(
    observations: list[RolloutObservation],
    *,
    ledger: RouterLedger,
    memory: TrajectoryMemory | None,
    epoch: int,
    pass_threshold: float,
    wasteful_episodes: int,
    wasteful_repeat_ratio: float,
    stuck_n: int,
    cooldown_m: int,
    enable_efficiency: bool,
    direction: str = "maximize",
) -> BatchRoutingResult:
    """Group batch rolls by task, classify into buckets, and build diagnosis items."""
    by_task: dict[str, list[RolloutObservation]] = {}
    for obs in observations:
        by_task.setdefault(obs.task_id, []).append(obs)

    buckets: dict[str, list[str]] = {
        BUCKET_ALL_PASS_EFFICIENT: [],
        BUCKET_ALL_PASS_WASTEFUL: [],
        BUCKET_MIXED: [],
        BUCKET_FIXABLE_FAIL: [],
        BUCKET_STUCK_FAIL: [],
        BUCKET_INFRA_ONLY: [],
    }
    result = BatchRoutingResult(buckets=buckets)

    for task_id, rolls in sorted(by_task.items()):
        entry = ledger.get(task_id)
        if 0 <= entry.cooldown_until_epoch <= epoch:
            ledger.renew_window(task_id)
            entry = ledger.get(task_id)

        bucket, passing, failing = classify_task_rolls(
            rolls,
            entry,
            epoch=epoch,
            pass_threshold=pass_threshold,
            wasteful_episodes=wasteful_episodes,
            wasteful_repeat_ratio=wasteful_repeat_ratio,
            stuck_n=stuck_n,
            direction=direction,
        )
        result.buckets[bucket].append(task_id)
        if bucket == BUCKET_INFRA_ONLY:
            continue

        ledger.record_encounter(task_id, n_pass=len(passing), bucket=bucket, epoch=epoch)
        if bucket == BUCKET_STUCK_FAIL and entry.cooldown_until_epoch < 0:
            ledger.start_cooldown(task_id, epoch=epoch, cooldown_m=cooldown_m)

        if bucket in ANCHOR_BUCKETS:
            result.anchors.append(task_id)
            if bucket == BUCKET_ALL_PASS_WASTEFUL and enable_efficiency and passing:
                result.efficiency_items.append(
                    DiagnosisTask(
                        task_id=task_id,
                        bucket=bucket,
                        fail_obs=passing[0],
                        pass_obs=None,
                        contrast_source="efficiency",
                    )
                )
        elif bucket == BUCKET_MIXED and failing and passing:
            result.contrast_items.append(
                DiagnosisTask(
                    task_id=task_id,
                    bucket=bucket,
                    fail_obs=failing[0],
                    pass_obs=passing[0],
                    contrast_source="same_task",
                )
            )
        elif bucket == BUCKET_FIXABLE_FAIL and failing:
            hist_pass = memory.lookup_pass(task_id) if memory is not None else None
            result.contrast_items.append(
                DiagnosisTask(
                    task_id=task_id,
                    bucket=bucket,
                    fail_obs=failing[0],
                    pass_obs=hist_pass,
                    contrast_source="trajectory_memory" if hist_pass is not None else "none",
                )
            )

    return result


# ---- Backlog, Proposals, Portfolio & Evolution History ----

def make_finding_id(step: str, module: str, task_id: str, index: int) -> str:
    payload = "\x1f".join((step, module, task_id, str(index)))
    return "f_" + hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


@dataclass
class FindingRecord:
    finding_id: str
    step: str
    module: str
    task_id: str
    lens: str
    is_culprit: bool
    fixable_now: bool
    parse_status: str = PARSE_OK
    support_tasks: list[str] = field(default_factory=list)
    raw_finding: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "step": self.step,
            "module": self.module,
            "task_id": self.task_id,
            "lens": self.lens,
            "is_culprit": self.is_culprit,
            "fixable_now": self.fixable_now,
            "parse_status": self.parse_status,
            "support_tasks": list(self.support_tasks),
            "raw_finding": dict(self.raw_finding),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FindingRecord:
        return cls(
            finding_id=str(data.get("finding_id") or ""),
            step=str(data.get("step") or ""),
            module=str(data.get("module") or ""),
            task_id=str(data.get("task_id") or ""),
            lens=str(data.get("lens") or ""),
            is_culprit=bool(data.get("is_culprit", False)),
            fixable_now=bool(data.get("fixable_now", False)),
            parse_status=str(data.get("parse_status") or PARSE_OK),
            support_tasks=list(data.get("support_tasks") or ()),
            raw_finding=dict(data.get("raw_finding") or {}),
        )


@dataclass
class RoutingDecision:
    lane: str
    action: str
    target_file: str = ""
    behavioral_delta: str = ""
    causal_hypothesis: str = ""
    rationale: str = ""
    other_module: str = ""
    dismissals: dict[str, str] = field(default_factory=dict)


def validate_routing_payload(raw: dict[str, Any] | None, *, active_files: list[str]) -> RoutingDecision:
    """Validate structured routing JSON against ModularRSI lane/action rules."""
    if not isinstance(raw, dict):
        raise ValueError("Missing routing object")
    lane = str(raw.get("lane") or "").strip().lower()
    action = str(raw.get("action") or "").strip().lower()
    if lane not in ALL_LANES:
        raise ValueError(f"Unknown routing lane: {lane!r}")
    allowed_actions = LANE_ALLOWED_ACTIONS.get(lane, frozenset())
    if action not in allowed_actions:
        raise ValueError(f"Lane {lane!r} forbids action {action!r}")

    behavioral_delta = str(raw.get("behavioral_delta") or "").strip()
    causal_hypothesis = str(raw.get("causal_hypothesis") or "").strip()
    rationale = str(raw.get("rationale") or "").strip()
    other_module = str(raw.get("other_module") or "").strip()
    target_file = str(raw.get("target_variant") or raw.get("target_file") or "").strip()

    if lane != LANE_OUT_OF_SCOPE and not behavioral_delta:
        raise ValueError("behavioral_delta is required for incumbent and novelty lanes")
    if not rationale:
        raise ValueError("rationale is required for routing")

    dismissals_raw = raw.get("dismissals")
    dismissals: dict[str, str] = {}
    if isinstance(dismissals_raw, dict):
        for key, val in dismissals_raw.items():
            if isinstance(key, str) and isinstance(val, str) and val.strip():
                dismissals[key.strip()] = val.strip()

    if lane == LANE_INCUMBENT:
        if not target_file:
            if len(active_files) == 1:
                target_file = active_files[0]
            else:
                raise ValueError("incumbent lane requires target_variant/target_file")
        elif active_files and target_file not in active_files:
            matched = [item for item in active_files if item.endswith(target_file) or target_file.endswith(item)]
            if len(matched) == 1:
                target_file = matched[0]
            else:
                raise ValueError(f"target_variant {target_file!r} is not in active module files")
    elif lane == LANE_NOVELTY and active_files:
        normalized_dismissals: dict[str, str] = {}
        for active in active_files:
            reason = dismissals.get(active)
            if not reason:
                matches = [
                    val
                    for key, val in dismissals.items()
                    if active.endswith(key) or key.endswith(active)
                ]
                reason = matches[0] if len(matches) == 1 else ""
            if not reason:
                raise ValueError(f"novelty lane requires non-empty dismissal for active file {active!r}")
            normalized_dismissals[active] = reason
        dismissals = normalized_dismissals
    elif lane == LANE_OUT_OF_SCOPE and not other_module:
        raise ValueError("out_of_scope lane requires other_module")

    return RoutingDecision(
        lane=lane,
        action=action,
        target_file=target_file,
        behavioral_delta=behavioral_delta,
        causal_hypothesis=causal_hypothesis,
        rationale=rationale,
        other_module=other_module,
        dismissals=dismissals,
    )


@dataclass
class ProposalRecord:
    proposal_id: str
    module: str
    lane: str
    action: str
    target_file: str = ""
    behavioral_delta: str = ""
    causal_hypothesis: str = ""
    state: str = STATE_OPEN
    finding_ids: list[str] = field(default_factory=list)
    support_tasks: list[str] = field(default_factory=list)
    created_step: str = ""
    updated_step: str = ""
    attempts: int = 0
    history: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "module": self.module,
            "lane": self.lane,
            "action": self.action,
            "target_file": self.target_file,
            "behavioral_delta": self.behavioral_delta,
            "causal_hypothesis": self.causal_hypothesis,
            "state": self.state,
            "finding_ids": list(self.finding_ids),
            "support_tasks": list(self.support_tasks),
            "created_step": self.created_step,
            "updated_step": self.updated_step,
            "attempts": self.attempts,
            "history": list(self.history),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProposalRecord:
        return cls(
            proposal_id=str(data.get("proposal_id") or ""),
            module=str(data.get("module") or ""),
            lane=str(data.get("lane") or ""),
            action=str(data.get("action") or ""),
            target_file=str(data.get("target_file") or ""),
            behavioral_delta=str(data.get("behavioral_delta") or ""),
            causal_hypothesis=str(data.get("causal_hypothesis") or ""),
            state=str(data.get("state") or STATE_OPEN),
            finding_ids=list(data.get("finding_ids") or ()),
            support_tasks=list(data.get("support_tasks") or ()),
            created_step=str(data.get("created_step") or ""),
            updated_step=str(data.get("updated_step") or ""),
            attempts=int(data.get("attempts") or 0),
            history=list(data.get("history") or ()),
        )


def _natural_age_key(step: str) -> tuple[tuple[int, str], ...]:
    parts = re.split(r"(\d+)", step or "")
    return tuple((int(part), "") if part.isdigit() else (-1, part) for part in parts if part)


def _stable_jitter(seed: int, proposal_id: str) -> str:
    return hashlib.sha1(f"{seed}\x1f{proposal_id}".encode()).hexdigest()


class ProposalBacklog:
    """Persistent per-module findings, proposals, dispositions, and portfolio selection."""

    def __init__(
        self,
        *,
        findings: dict[str, FindingRecord] | None = None,
        proposals: dict[str, ProposalRecord] | None = None,
        dispositions: dict[str, str] | None = None,
        next_ordinal: int = 1,
    ) -> None:
        self.findings: dict[str, FindingRecord] = dict(findings or {})
        self.proposals: dict[str, ProposalRecord] = dict(proposals or {})
        self.dispositions: dict[str, str] = dict(dispositions or {})
        self.next_ordinal: int = next_ordinal

    def add_finding(self, record: FindingRecord) -> FindingRecord:
        existing = self.findings.get(record.finding_id)
        if existing is not None:
            return existing
        self.findings[record.finding_id] = record
        return record

    def is_finding_placed(self, finding_id: str) -> bool:
        if finding_id in self.dispositions:
            return True
        return any(finding_id in prop.finding_ids for prop in self.proposals.values())

    def record_disposition(self, finding_id: str, disposition: str) -> None:
        self.dispositions[finding_id] = disposition

    def open_proposals(
        self,
        module: str,
        *,
        lane: str | None = None,
        target_file: str | None = None,
    ) -> list[ProposalRecord]:
        out: list[ProposalRecord] = []
        for prop in self.proposals.values():
            if prop.module != module or prop.state != STATE_OPEN:
                continue
            if lane is not None and prop.lane != lane:
                continue
            if target_file is not None and prop.target_file != target_file:
                continue
            out.append(prop)
        return out

    def create_proposal(
        self,
        *,
        module: str,
        step: str,
        routing: RoutingDecision,
        finding: FindingRecord,
    ) -> ProposalRecord:
        pid = f"p_{self.next_ordinal:04d}"
        self.next_ordinal += 1
        prop = ProposalRecord(
            proposal_id=pid,
            module=module,
            lane=routing.lane,
            action=routing.action,
            target_file=routing.target_file,
            behavioral_delta=routing.behavioral_delta,
            causal_hypothesis=routing.causal_hypothesis,
            state=STATE_OPEN,
            finding_ids=[finding.finding_id],
            support_tasks=list(dict.fromkeys(finding.support_tasks)),
            created_step=step,
            updated_step=step,
        )
        self.proposals[pid] = prop
        return prop

    def link_finding(self, proposal_id: str, finding: FindingRecord, *, step: str) -> ProposalRecord:
        prop = self.proposals.get(proposal_id)
        if prop is None:
            raise KeyError(f"Unknown proposal: {proposal_id}")
        if prop.state not in (STATE_OPEN, STATE_SELECTED):
            raise ValueError(f"Cannot attach finding to proposal {proposal_id} in state {prop.state}")
        if finding.finding_id not in prop.finding_ids:
            prop.finding_ids.append(finding.finding_id)
        for task_id in finding.support_tasks:
            if task_id and task_id not in prop.support_tasks:
                prop.support_tasks.append(task_id)
        prop.updated_step = step
        return prop

    def transition(
        self,
        proposal_id: str,
        *,
        step: str,
        target_state: str,
        reason: str = "",
        taboo_after_attempts: int = 2,
    ) -> ProposalRecord:
        prop = self.proposals.get(proposal_id)
        if prop is None:
            raise KeyError(f"Unknown proposal: {proposal_id}")
        allowed = ALLOWED_TRANSITIONS.get(prop.state, frozenset())
        if target_state not in allowed:
            raise ValueError(f"Illegal transition {prop.state} -> {target_state} for {proposal_id}")
        if target_state == STATE_TABOO and prop.state == STATE_REJECTED_IMPLEMENTATION:
            if prop.attempts < taboo_after_attempts:
                raise ValueError(
                    f"Proposal {proposal_id} has only {prop.attempts} attempt(s); cannot mark taboo before "
                    f"{taboo_after_attempts} attempts"
                )
        prop.state = target_state
        prop.updated_step = step
        if target_state == STATE_ATTEMPTED:
            prop.attempts += 1
        prop.history.append({"step": step, "to": target_state, "reason": reason[:300]})
        return prop

    def select_portfolio(
        self,
        module: str,
        *,
        max_lanes: int,
        seed: int,
    ) -> list[ProposalRecord]:
        """Select at most one open proposal per lane (incumbent, novelty), up to max_lanes."""
        if max_lanes <= 0:
            return []
        open_props = self.open_proposals(module)
        if not open_props:
            return []

        windows_by_pid: dict[str, set[str]] = {}
        for prop in open_props:
            windows: set[str] = set()
            for fid in prop.finding_ids:
                frec = self.findings.get(fid)
                if frec is not None and frec.step:
                    windows.add(frec.step)
            windows_by_pid[prop.proposal_id] = windows

        def rank_key(prop: ProposalRecord) -> tuple:
            unique_tasks = len(set(prop.support_tasks))
            unique_windows = len(windows_by_pid.get(prop.proposal_id, set()))
            return (
                prop.attempts,
                _natural_age_key(prop.created_step),
                -unique_tasks,
                -unique_windows,
                _stable_jitter(seed, prop.proposal_id),
            )

        winners: list[ProposalRecord] = []
        for lane in ACTIVE_LANES:
            in_lane = [prop for prop in open_props if prop.lane == lane]
            if in_lane:
                winners.append(min(in_lane, key=rank_key))
        if len(winners) <= max_lanes:
            return winners
        return sorted(winners, key=rank_key)[:max_lanes]

    def to_dict(self) -> dict[str, Any]:
        return {
            "findings": {fid: rec.to_dict() for fid, rec in sorted(self.findings.items())},
            "proposals": {pid: prop.to_dict() for pid, prop in sorted(self.proposals.items())},
            "dispositions": dict(self.dispositions),
            "next_ordinal": self.next_ordinal,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProposalBacklog:
        raw_findings = data.get("findings") or {}
        raw_proposals = data.get("proposals") or {}
        findings = {str(k): FindingRecord.from_dict(v) for k, v in raw_findings.items() if isinstance(v, dict)}
        proposals = {str(k): ProposalRecord.from_dict(v) for k, v in raw_proposals.items() if isinstance(v, dict)}
        dispositions = {str(k): str(v) for k, v in (data.get("dispositions") or {}).items()}
        return cls(
            findings=findings,
            proposals=proposals,
            dispositions=dispositions,
            next_ordinal=int(data.get("next_ordinal") or 1),
        )


class EvolutionHistory:
    """Append-only memory of module edits and verdicts to prevent oscillation (editor_memory.py)."""

    def __init__(self, entries: list[dict[str, Any]] | None = None) -> None:
        self.entries: list[dict[str, Any]] = list(entries or ())

    def record(
        self,
        *,
        epoch: int,
        module: str,
        change: str,
        verdict: str,
        proposal_id: str = "",
        snapshot_id: str = "",
    ) -> None:
        self.entries.append(
            {
                "epoch": epoch,
                "module": module,
                "change": (change or "").strip()[:280],
                "verdict": verdict,
                "proposal_id": proposal_id,
                "snapshot_id": snapshot_id,
            }
        )

    def render_for_module(self, module: str, limit: int = 12) -> str:
        rows = [entry for entry in self.entries if entry.get("module") == module]
        if not rows:
            return "(no prior modifications to this module)"
        recent = rows[-limit:]
        lines = [
            "Recent modifications to this module (oldest to newest):",
            "| epoch | proposal | change | verdict |",
            "|---|---|---|---|",
        ]
        for row in recent:
            lines.append(
                f"| {row.get('epoch', '?')} | {row.get('proposal_id', '')} | "
                f"{str(row.get('change') or '')[:90]} | {row.get('verdict', '')} |"
            )
        taboo = [
            row
            for row in rows
            if row.get("verdict") in ("rolled_back", "rejected_proposal", "taboo")
        ]
        if taboo:
            lines.append("")
            lines.append("DO NOT repeat these previously rejected or rolled-back changes:")
            for row in taboo[-limit:]:
                lines.append(f"- {str(row.get('change') or '')[:120]}")
        return "\n".join(lines)

    def to_list(self) -> list[dict[str, Any]]:
        return list(self.entries)


@dataclass
class ReviewHealth:
    """Circuit breaker tracking review verdict parse skips (review_verdict.py)."""

    total_reviews: int = 0
    total_skips: int = 0
    consecutive_skips: int = 0

    def record(self, *, skipped: bool) -> None:
        self.total_reviews += 1
        if skipped:
            self.total_skips += 1
            self.consecutive_skips += 1
        else:
            self.consecutive_skips = 0

    @property
    def tripped(self) -> bool:
        if self.consecutive_skips >= 3:
            return True
        if self.total_reviews >= 10:
            return (self.total_skips / self.total_reviews) > 0.10
        return False

    def to_dict(self) -> dict[str, int]:
        return {
            "total_reviews": self.total_reviews,
            "total_skips": self.total_skips,
            "consecutive_skips": self.consecutive_skips,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewHealth:
        return cls(
            total_reviews=int(data.get("total_reviews") or 0),
            total_skips=int(data.get("total_skips") or 0),
            consecutive_skips=int(data.get("consecutive_skips") or 0),
        )


# ---- Rebase & Promotion planning (rebase.py & promotion.py) ----

def _file_digest(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _diff_fingerprint(changed: dict[str, bytes | None]) -> str:
    if not changed:
        return ""
    parts: list[str] = []
    for path, content in sorted(changed.items()):
        digest = "<DELETED>" if content is None else _file_digest(content)
        parts.append(f"{path}\x1f{digest}")
    return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()


@dataclass
class RebasePlan:
    merged_writes: dict[str, bytes] = field(default_factory=dict)
    merged_deletes: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    absorbed: bool = False
    diff_hash_before: str = ""
    diff_hash_after: str = ""

    @property
    def gates_reused(self) -> tuple[str, ...]:
        if self.diff_hash_before and self.diff_hash_before == self.diff_hash_after:
            return CHANGE_LOCAL_GATES
        return ()

    @property
    def gates_to_rerun(self) -> tuple[str, ...]:
        if self.diff_hash_before and self.diff_hash_before == self.diff_hash_after:
            return TREE_WIDE_GATES
        return ALL_GATES


def compute_disjoint_rebase(
    old_parent_files: dict[str, bytes],
    new_parent_files: dict[str, bytes],
    lane_files: dict[str, bytes],
) -> RebasePlan:
    """Compute a file-level three-way rebase of lane_files onto new_parent_files."""
    all_paths = sorted(set(old_parent_files) | set(new_parent_files) | set(lane_files))
    mine: dict[str, bytes | None] = {}
    theirs: dict[str, bytes | None] = {}
    for path in all_paths:
        old_val = old_parent_files.get(path)
        new_val = new_parent_files.get(path)
        lane_val = lane_files.get(path)
        if lane_val != old_val:
            mine[path] = lane_val
        if new_val != old_val:
            theirs[path] = new_val

    conflicts: list[str] = []
    writes: dict[str, bytes] = {}
    deletes: list[str] = []
    after_diff: dict[str, bytes | None] = {}

    for path, lane_val in sorted(mine.items()):
        if path in theirs and theirs.get(path) != lane_val:
            conflicts.append(path)
            continue
        current_new = new_parent_files.get(path)
        if lane_val != current_new:
            after_diff[path] = lane_val
            if lane_val is None:
                deletes.append(path)
            else:
                writes[path] = lane_val

    absorbed = bool(mine) and not conflicts and not after_diff
    return RebasePlan(
        merged_writes=writes,
        merged_deletes=deletes,
        conflicts=conflicts,
        absorbed=absorbed,
        diff_hash_before=_diff_fingerprint(mine),
        diff_hash_after=_diff_fingerprint(after_diff),
    )


def plan_lane_promotion_order(
    passing_lanes: list[str],
    *,
    novelty_first: bool = False,
) -> list[str]:
    """Order passing lanes for promotion; incumbent first unless novelty_first=True."""
    order = (LANE_NOVELTY, LANE_INCUMBENT) if novelty_first else (LANE_INCUMBENT, LANE_NOVELTY)
    return sorted(
        passing_lanes,
        key=lambda lane: order.index(lane) if lane in order else len(order),
    )


# ---- Static Program Check (Paper Section 3.5 & smoke_tests.py) ----

def _collect_class_members(node: ast.ClassDef) -> set[str]:
    defined: set[str] = set()
    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defined.add(item.name)
            for sub in ast.walk(item):
                if isinstance(sub, ast.Assign):
                    for tgt in sub.targets:
                        is_self_attr = (
                            isinstance(tgt, ast.Attribute)
                            and isinstance(tgt.value, ast.Name)
                            and tgt.value.id == "self"
                        )
                        if is_self_attr:
                            defined.add(tgt.attr)
                elif isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Attribute):
                    if isinstance(sub.target.value, ast.Name) and sub.target.value.id == "self":
                        defined.add(sub.target.attr)
        elif isinstance(item, ast.Assign):
            for tgt in item.targets:
                if isinstance(tgt, ast.Name):
                    defined.add(tgt.id)
        elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
            defined.add(item.target.id)
    return defined


def _collect_target_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, (ast.Store, ast.Del)):
            names.add(sub.id)
    return names


def _collect_module_bindings(tree: ast.Module) -> set[str]:
    import builtins

    bound: set[str] = set(dir(builtins)) | {"__name__", "__file__", "__doc__", "__package__", "__spec__"}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(stmt.name)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                if alias.name != "*":
                    bound.add(alias.asname or alias.name)
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            bound.update(_collect_target_names(stmt))
    return bound


def _collect_function_locals(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    names: set[str] = set()
    args = fn.args
    for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
        names.add(arg.arg)
    if args.vararg:
        names.add(args.vararg.arg)
    if args.kwarg:
        names.add(args.kwarg.arg)
    for sub in ast.walk(fn):
        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(sub.name)
        elif isinstance(sub, ast.ExceptHandler) and sub.name:
            names.add(sub.name)
        elif isinstance(sub, ast.Import):
            for alias in sub.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(sub, ast.ImportFrom):
            for alias in sub.names:
                if alias.name != "*":
                    names.add(alias.asname or alias.name)
        elif isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
            names.add(sub.id)
        elif isinstance(sub, ast.arg):
            names.add(sub.arg)
    return names


def _audit_python_ast(path: str, source: str) -> list[str]:
    """Run static AST syntax, self-attribute (incl. same-file bases), and undefined-name checks."""
    issues: list[str] = []
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        return [f"{path}: SyntaxError at line {exc.lineno}: {exc.msg}"]

    has_star_import = any(
        isinstance(stmt, ast.ImportFrom) and any(alias.name == "*" for alias in stmt.names)
        for stmt in tree.body
    )
    classes: dict[str, ast.ClassDef] = {
        stmt.name: stmt for stmt in tree.body if isinstance(stmt, ast.ClassDef)
    }
    members_by_class: dict[str, set[str]] = {
        name: _collect_class_members(cls_node) for name, cls_node in classes.items()
    }

    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        defined_names = set(members_by_class.get(node.name) or _collect_class_members(node))
        has_external_base = False
        for base in node.bases:
            if isinstance(base, ast.Name) and base.id in members_by_class:
                defined_names.update(members_by_class[base.id])
            elif isinstance(base, ast.Name) and base.id == "object":
                continue
            else:
                has_external_base = True
        if has_external_base:
            continue
        for item in node.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for sub in ast.walk(item):
                if not isinstance(sub, ast.Attribute) or not isinstance(sub.ctx, ast.Load):
                    continue
                if isinstance(sub.value, ast.Name) and sub.value.id == "self":
                    attr = sub.attr
                    if not attr.startswith("__") and attr not in defined_names:
                        issues.append(
                            f"{path}: class {node.name} references self.{attr} at line {sub.lineno}, "
                            "which is not defined on the class"
                        )

    if not has_star_import:
        module_bound = _collect_module_bindings(tree)
        for stmt in tree.body:
            if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            visible = module_bound | _collect_function_locals(stmt)
            for body_stmt in stmt.body:
                for sub in ast.walk(body_stmt):
                    if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load) and sub.id not in visible:
                        issues.append(
                            f"{path}: function {stmt.name} references undefined name {sub.id!r} at line {sub.lineno}"
                        )
    return issues


def check_action_gate(
    action: str,
    target_file: str,
    changed_paths: list[str],
    before_files: dict[str, bytes],
    after_files: dict[str, bytes],
) -> list[str]:
    """Lightweight Gate 1 action consistency check (modify/replace touches target; add creates/expands)."""
    issues: list[str] = []
    act = (action or "").strip().lower()
    if act in (ACTION_MODIFY, ACTION_REPLACE) and target_file:
        if target_file in before_files and target_file not in changed_paths:
            issues.append(
                f"action_gate: action={act!r} targeted {target_file!r}, but that file was not modified"
            )
    elif act == ACTION_ADD:
        added_files = [p for p in changed_paths if p not in before_files and p in after_files]
        grew_existing = any(
            len(after_files.get(p, b"")) > len(before_files.get(p, b"")) for p in changed_paths
        )
        if not added_files and not grew_existing:
            issues.append("action_gate: action='add' did not add a new file or new content")
    return issues


def run_program_check(
    candidate_files: dict[str, bytes],
    changed_paths: list[str],
) -> tuple[bool, list[str]]:
    """Static Program Check gate (Paper Sec 3.5): non-empty, AST parse, JSON/YAML validity."""
    failures: list[str] = []
    for path in sorted(changed_paths):
        raw = candidate_files.get(path)
        if raw is None:
            continue
        try:
            text_val = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            failures.append(f"{path}: non-UTF-8 content ({exc})")
            continue
        if not text_val.strip():
            failures.append(f"{path}: file is empty after edit")
            continue
        lower = path.lower()
        if lower.endswith(".py"):
            failures.extend(_audit_python_ast(path, text_val))
        elif lower.endswith(".json"):
            try:
                json.loads(text_val)
            except ValueError as exc:
                failures.append(f"{path}: invalid JSON ({exc})")
        elif lower.endswith((".yaml", ".yml")):
            try:
                yaml.safe_load(text_val)
            except yaml.YAMLError as exc:
                failures.append(f"{path}: invalid YAML ({exc})")
    return not failures, failures


# ---- Cross-Epoch Confirm / Rollback (confirm.py) ----

def evaluate_paired_regression(
    baseline_rewards: dict[str, list[float]],
    candidate_rewards: dict[str, list[float]],
    *,
    min_shared: int,
    margin: float,
) -> dict[str, Any] | None:
    """Compare candidate vs baseline pass rate on shared tasks; return regression dict if regressed."""
    shared = sorted(set(baseline_rewards) & set(candidate_rewards))
    if len(shared) < min_shared:
        return None
    cand_rates: list[float] = []
    base_rates: list[float] = []
    for task_id in shared:
        c_vals = candidate_rewards.get(task_id) or []
        b_vals = baseline_rewards.get(task_id) or []
        if not c_vals or not b_vals:
            continue
        cand_rates.append(statistics.mean(c_vals))
        base_rates.append(statistics.mean(b_vals))
    if len(cand_rates) < min_shared:
        return None
    cand_mean = statistics.mean(cand_rates)
    base_mean = statistics.mean(base_rates)
    delta = cand_mean - base_mean
    if delta < -margin:
        return {
            "shared_tasks": len(cand_rates),
            "candidate_rate": cand_mean,
            "baseline_rate": base_mean,
            "delta": delta,
        }
    return None
