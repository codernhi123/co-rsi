"""H -> D -> M TraceToJevDatasetBridge converting Harness rollout traces into JEV decision samples."""

from __future__ import annotations

import hashlib
import random
from collections.abc import Mapping, Sequence

from corsi.substrate.storage.decontaminate import (
    DecontaminationGuard,
    normalize_text_for_overlap,
)

DEFAULT_STOP_CANDIDATES = (
    "accept: answer is verified and grounded in retrieved evidence",
    "continue: evidence is incomplete or unverified, run another retrieval/check step",
)


def _item_accuracy(item: dict) -> float:
    scores = item.get("scores") or {}
    for key in ("hard_accuracy", "score", "correct", "exact_match", "f1", "lite_exact_match"):
        if key in scores and scores[key] is not None:
            return float(scores[key])
    return 0.0


def _item_f1(item: dict) -> float:
    scores = item.get("scores") or {}
    if scores.get("f1") is not None:
        return float(scores["f1"])
    return _item_accuracy(item)


def _collect_execution_outputs(item: dict) -> list[dict]:
    outputs: list[dict] = []
    for call in item.get("calls") or ():
        if call.get("stage") != "execute":
            continue
        res = call.get("result")
        if isinstance(res, dict) and isinstance(res.get("output"), dict):
            outputs.append(res["output"])
    return outputs


def _tool_call_info(step: dict) -> dict | None:
    if not isinstance(step, dict):
        return None
    rec = step.get("record") if step.get("type") == "runtime_event" else step
    if not isinstance(rec, dict):
        return None
    kind = rec.get("kind") or rec.get("event")
    if kind != "tool_call" and step.get("type") != "tool_call":
        return None
    args = rec.get("args") or step.get("args") or {}
    cmd = str(args.get("command") or "").strip() if isinstance(args, dict) else ""
    result_raw = rec.get("result") or step.get("result") or ""
    result_str = str(result_raw)
    broken = False
    if '"skipped_by_jev": true' in result_str:
        broken = False
    elif "command not found" in result_str or "No such file or directory" in result_str:
        broken = True
    elif '"exit_code":' in result_str:
        for code in ("127", "2"):
            if f'"exit_code": {code}' in result_str:
                broken = True
                break
    return {
        "command": cmd,
        "broken": broken,
        "skipped": '"skipped_by_jev": true' in result_str,
    }


def _counterfactual_gold_index(
    *,
    predicted_index: int,
    num_candidates: int,
    success: bool,
    candidates: Sequence[str],
    hook: str = "before_final",
    f1_score: float = 0.0,
    is_disagreement: bool = False,
    is_last_after_tool: bool = False,
    has_subsequent_tool: bool = False,
    tool_count: int = 0,
    command_broken_or_dup: bool = False,
) -> tuple[int, str]:
    """Assign trajectory-aware counterfactual supervision with disagreement & near-miss calibration."""
    if num_candidates <= 1:
        return 0, "hard"
    pred = max(0, min(num_candidates - 1, int(predicted_index)))

    if hook == "after_tool":
        # 0 = sufficient, 1 = need_more_hops
        if success:
            if is_last_after_tool or not has_subsequent_tool:
                return 0, "hard"
            return 1, "hard"
        if f1_score >= 0.5:
            # Retrieved evidence already yielded the answer entity; stop over-triggering need_more_hops.
            return 0, "soft"
        if is_disagreement and tool_count >= 5:
            return 0, "soft"
        return 1, "soft"

    if hook == "before_tool":
        # 0 = allow, 1 = skip
        if command_broken_or_dup:
            return 1, "soft"
        if success:
            return pred, "hard"
        if pred == 1:
            # Unblock legitimate searches skipped on failed/disagreement trajectories.
            return 0, "soft"
        if is_disagreement and tool_count >= 8:
            return 1, "soft"
        return 0, "soft"

    # before_final (0 = accept, 1 = continue)
    if success:
        return (0, "hard") if pred == 0 else (pred, "soft")
    if (is_disagreement or f1_score >= 0.5) and pred == 1:
        # JEV rejected an answer that was already right/solvable without JEV; stop over-rejecting.
        return 0, "soft"
    if pred == 0:
        return 1, "soft"
    for idx, cand in enumerate(candidates):
        if idx != pred and "continue" in cand.lower():
            return idx, "soft"
    return (pred + 1) % num_candidates, "soft"


def _item_tokens(item: dict) -> float:
    scores = item.get("scores") or {}
    raw = scores.get("tokens")
    if isinstance(raw, (int, float)) and raw > 0:
        return float(raw)
    total = 0.0
    for out in _collect_execution_outputs(item):
        t = out.get("tokens")
        if isinstance(t, (int, float)) and t > 0:
            total += float(t)
    return total


def _is_boundary_uncertain(rec: dict) -> bool:
    probs = rec.get("probs")
    if isinstance(probs, (list, tuple)) and probs:
        try:
            p0 = float(probs[0])
            return 0.25 <= p0 <= 0.75
        except (TypeError, ValueError):
            return False
    return False


def _compute_candidate_rewards(
    *,
    num_candidates: int,
    gold_idx: int,
    pred_idx: int,
    success: bool,
    is_disagreement: bool,
    hook: str,
    episode_tokens: float,
    mean_solved_tokens: float,
    baseline_info: Mapping[str, object] | None = None,
    efficiency_reward_coef: float = 0.35,
    disagreement_penalty: float = 0.50,
    rescue_bonus: float = 0.30,
) -> list[float]:
    rewards = [0.0] * num_candidates
    if not (0 <= gold_idx < num_candidates):
        return rewards

    if success:
        bonus = 0.0
        if mean_solved_tokens > 0.0 and episode_tokens > 0.0:
            eff = max(-0.3, min(0.3, 1.0 - (episode_tokens / mean_solved_tokens)))
            bonus += efficiency_reward_coef * eff
        if isinstance(baseline_info, Mapping):
            base_em = float(baseline_info.get("exact_match", 0.0) or 0.0)
            base_tokens = float(baseline_info.get("tokens", 0.0) or 0.0)
            if base_em < 0.5 and hook in ("before_final", "after_tool") and pred_idx == 1:
                # Counterfactual rescue: JEV intervened when no-JEV failed and achieved EM=1.
                bonus += rescue_bonus
            elif base_em >= 0.5 and base_tokens > 0.0 and episode_tokens > 0.0:
                rel_save = max(-0.3, min(0.3, (base_tokens - episode_tokens) / base_tokens))
                bonus += 0.25 * rel_save
        rewards[gold_idx] = round(max(0.5, 1.0 + bonus), 4)
    else:
        # Strict anti-cheating rule: never award efficiency bonus on failed trajectories.
        rewards[gold_idx] = 1.0
        if is_disagreement and 0 <= pred_idx < num_candidates and pred_idx != gold_idx:
            rewards[pred_idx] = round(-abs(disagreement_penalty), 4)
    return rewards


def extract_decision_records_from_rollout(
    rollout_report: dict,
    *,
    max_records: int = 256,
    no_jev_solved_ids: Sequence[str] | set[str] | frozenset[str] = (),
    no_jev_baseline_tasks: Mapping[str, Mapping[str, object]] | None = None,
    disagreement_weight: int = 3,
    hard_failure_weight: int = 1,
    enable_cost_aware_rewards: bool = False,
    efficiency_reward_coef: float = 0.35,
    disagreement_penalty: float = 0.50,
    rescue_bonus: float = 0.30,
) -> list[dict]:
    """Extract System-1 JEV decision training records from Harness rollout items & jev_gate events."""
    records: list[dict] = []
    items = list(rollout_report.get("items") or ())
    snap_id = str(rollout_report.get("snapshot_id") or "rollout")[:12]
    no_jev_set = {str(t) for t in no_jev_solved_ids}
    if not no_jev_set and isinstance(no_jev_baseline_tasks, Mapping):
        no_jev_set = {
            str(tid)
            for tid, info in no_jev_baseline_tasks.items()
            if isinstance(info, Mapping) and float(info.get("exact_match", 0.0) or 0.0) >= 0.5
        }

    solved_token_samples = [
        _item_tokens(it)
        for it in items
        if it.get("status") == "graded" and _item_accuracy(it) >= 0.5 and _item_tokens(it) > 0.0
    ]
    all_token_samples = [_item_tokens(it) for it in items if _item_tokens(it) > 0.0]
    mean_solved_tokens = (
        sum(solved_token_samples) / len(solved_token_samples)
        if solved_token_samples
        else (sum(all_token_samples) / len(all_token_samples) if all_token_samples else 0.0)
    )

    for item in items:
        if item.get("status") not in ("graded", "error"):
            continue
        task_id = str(item.get("task_id") or "")
        acc = _item_accuracy(item) if item.get("status") == "graded" else 0.0
        f1 = _item_f1(item) if item.get("status") == "graded" else 0.0
        ep_tokens = _item_tokens(item)
        success = acc >= 0.5
        is_disagreement = bool(task_id in no_jev_set and not success)
        base_weight = (
            max(1, int(disagreement_weight))
            if is_disagreement
            else (max(1, int(hard_failure_weight)) if not success else 1)
        )
        baseline_info = no_jev_baseline_tasks.get(task_id) if isinstance(no_jev_baseline_tasks, Mapping) else None
        outputs = _collect_execution_outputs(item)

        extracted_for_item = 0
        for out_idx, out in enumerate(outputs):
            task_prompt = str(out.get("task_prompt") or "")
            answer = str(out.get("answer") or "")
            trace = list(out.get("trace") or ())

            tool_steps: list[tuple[int, dict]] = []
            jev_steps: list[tuple[int, dict]] = []
            for s_idx, step in enumerate(trace):
                if not isinstance(step, dict):
                    continue
                t_info = _tool_call_info(step)
                if t_info is not None:
                    tool_steps.append((s_idx, t_info))
                rec = step.get("record") if step.get("type") == "runtime_event" else step
                if isinstance(rec, dict) and (rec.get("kind") or rec.get("event")) == "jev_gate_decision":
                    jev_steps.append((s_idx, rec))

            after_tool_indices = [s_idx for s_idx, r in jev_steps if str(r.get("hook") or "") == "after_tool"]
            last_after_tool_sidx = after_tool_indices[-1] if after_tool_indices else -1
            seen_cmds: set[str] = set()
            tool_cursor = 0

            # 1. Extract explicit System-1 gate decisions logged by middleware/jev_gate.py
            for s_idx, rec in jev_steps:
                candidates = list(rec.get("candidates") or DEFAULT_STOP_CANDIDATES)
                if len(candidates) < 2:
                    continue
                hook = str(rec.get("hook") or "before_final")
                pred_idx = int(rec.get("predicted_index", 0))

                has_subsequent_tool = any(t_idx > s_idx for t_idx, _ in tool_steps)
                cmd_broken_or_dup = False
                if hook == "before_tool":
                    while tool_cursor < len(tool_steps) and tool_steps[tool_cursor][0] < s_idx:
                        c = tool_steps[tool_cursor][1]["command"]
                        if c:
                            seen_cmds.add(c)
                        tool_cursor += 1
                    if tool_cursor < len(tool_steps):
                        t_info = tool_steps[tool_cursor][1]
                        cmd = t_info["command"]
                        cmd_broken_or_dup = bool(t_info["broken"] or (cmd and cmd in seen_cmds))

                gold_idx, label_type = _counterfactual_gold_index(
                    predicted_index=pred_idx,
                    num_candidates=len(candidates),
                    success=success,
                    candidates=candidates,
                    hook=hook,
                    f1_score=f1,
                    is_disagreement=is_disagreement,
                    is_last_after_tool=(s_idx == last_after_tool_sidx),
                    has_subsequent_tool=has_subsequent_tool,
                    tool_count=len(tool_steps),
                    command_broken_or_dup=cmd_broken_or_dup,
                )
                prompt_text = str(rec.get("prompt") or f"Task: {task_prompt[:400]}\nCandidate Answer: {answer[:400]}")
                digest = hashlib.sha256(
                    f"{snap_id}:{task_id}:{out_idx}:{extracted_for_item}:{prompt_text}".encode()
                ).hexdigest()[:12]
                boundary_uncertain = _is_boundary_uncertain(rec)
                rec_weight = base_weight + (1 if (enable_cost_aware_rewards and boundary_uncertain) else 0)
                entry = dict(
                    sample_id=f"trace-{snap_id}-{task_id}-{digest}",
                    category=f"jev_{hook}",
                    decision_type="choice",
                    prompt=prompt_text,
                    candidates=[str(c) for c in candidates],
                    gold_index=gold_idx,
                    label_type=label_type,
                    tier="tier2",
                    source="harness_trace_bridge",
                    origin_task_id=task_id,
                    outcome_accuracy=round(acc, 4),
                    outcome_f1=round(f1, 4),
                    disagreement=is_disagreement,
                    boundary_uncertain=boundary_uncertain,
                    sample_weight=rec_weight,
                )
                if enable_cost_aware_rewards:
                    entry["candidate_rewards"] = _compute_candidate_rewards(
                        num_candidates=len(candidates),
                        gold_idx=gold_idx,
                        pred_idx=pred_idx,
                        success=success,
                        is_disagreement=is_disagreement,
                        hook=hook,
                        episode_tokens=ep_tokens,
                        mean_solved_tokens=mean_solved_tokens,
                        baseline_info=baseline_info,
                        efficiency_reward_coef=efficiency_reward_coef,
                        disagreement_penalty=disagreement_penalty,
                        rescue_bonus=rescue_bonus,
                    )
                records.append(entry)
                extracted_for_item += 1
                if len(records) >= max_records:
                    return records

            # 2. Fallback synthesis when Harness ran without jev_gate_decision logs (e.g. baseline round)
            if extracted_for_item == 0 and (task_prompt or answer):
                tool_count = len(tool_steps)
                prompt_text = (
                    f"[BeforeFinal Verification]\n"
                    f"Question: {task_prompt[:500]}\n"
                    f"ToolCallsExecuted: {tool_count}\n"
                    f"ProposedAnswer: {answer[:400]}"
                )
                gold_idx = 0 if success else 1
                digest = hashlib.sha256(f"{snap_id}:{task_id}:{prompt_text}".encode()).hexdigest()[:12]
                synth_entry = dict(
                    sample_id=f"trace-synth-{snap_id}-{task_id}-{digest}",
                    category="jev_before_final",
                    decision_type="choice",
                    prompt=prompt_text,
                    candidates=list(DEFAULT_STOP_CANDIDATES),
                    gold_index=gold_idx,
                    label_type="hard" if success else "soft",
                    tier="tier2",
                    source="harness_trace_bridge",
                    origin_task_id=task_id,
                    outcome_accuracy=round(acc, 4),
                    outcome_f1=round(f1, 4),
                    disagreement=is_disagreement,
                    sample_weight=base_weight,
                )
                if enable_cost_aware_rewards:
                    synth_entry["candidate_rewards"] = _compute_candidate_rewards(
                        num_candidates=len(DEFAULT_STOP_CANDIDATES),
                        gold_idx=gold_idx,
                        pred_idx=gold_idx,
                        success=success,
                        is_disagreement=is_disagreement,
                        hook="before_final",
                        episode_tokens=ep_tokens,
                        mean_solved_tokens=mean_solved_tokens,
                        baseline_info=baseline_info,
                        efficiency_reward_coef=efficiency_reward_coef,
                        disagreement_penalty=disagreement_penalty,
                        rescue_bonus=rescue_bonus,
                    )
                records.append(synth_entry)
                if len(records) >= max_records:
                    return records

    return records


def mix_trace_and_anchor_pool(
    *,
    fresh_records: Sequence[dict],
    anchor_records: Sequence[dict],
    fresh_ratio: float = 0.70,
    max_total: int = 1024,
    seed_key: str = "trace-bridge",
    decontamination_guard: DecontaminationGuard | None = None,
) -> tuple[list[dict], dict]:
    """Mix ~70% fresh H->D->M trace records with ~30% anchor replay and enforce decontamination."""
    ratio = max(0.0, min(1.0, float(fresh_ratio)))
    seed_int = int.from_bytes(hashlib.sha256(seed_key.encode("utf-8")).digest()[:8], "big")
    rng = random.Random(seed_int)

    dedup_fresh: dict[str, dict] = {}
    decontaminated_dropped = 0

    for row in fresh_records:
        if not isinstance(row, dict) or not row.get("prompt") or not row.get("candidates"):
            continue
        if decontamination_guard is not None and decontamination_guard.is_contaminated(row):
            decontaminated_dropped += 1
            continue
        norm = normalize_text_for_overlap(str(row["prompt"]))
        copied = dict(row)
        copied.setdefault("source", "harness_trace_bridge")
        prev = dedup_fresh.get(norm)
        if prev is None or int(copied.get("sample_weight", 1)) > int(prev.get("sample_weight", 1)):
            dedup_fresh[norm] = copied

    clean_fresh: list[dict] = []
    disagreement_fresh_count = 0
    for copied in dedup_fresh.values():
        weight = max(1, min(5, int(copied.get("sample_weight", 1) or 1)))
        if copied.get("disagreement"):
            disagreement_fresh_count += 1
        clean_fresh.append(copied)
        for rep in range(1, weight):
            dup = dict(copied)
            dup["sample_id"] = f"{copied.get('sample_id', 'trace')}#prio{rep}"
            clean_fresh.append(dup)

    clean_anchor: list[dict] = []
    for row in anchor_records:
        if not isinstance(row, dict) or not row.get("prompt") or not row.get("candidates"):
            continue
        if decontamination_guard is not None and decontamination_guard.is_contaminated(row):
            decontaminated_dropped += 1
            continue
        copied = dict(row)
        copied.setdefault("source", "anchor_replay")
        clean_anchor.append(copied)

    rng.shuffle(clean_fresh)
    # Prioritize disagreement and weighted hard samples toward the front before quota slicing
    clean_fresh.sort(
        key=lambda r: (
            0 if r.get("disagreement") else 1,
            -int(r.get("sample_weight", 1) or 1),
        )
    )
    rng.shuffle(clean_anchor)

    if not clean_fresh:
        selected_anchor = clean_anchor[:max_total]
        stats = dict(
            fresh_available=0,
            anchor_available=len(clean_anchor),
            fresh_selected=0,
            anchor_selected=len(selected_anchor),
            actual_fresh_ratio=0.0,
            decontaminated_dropped=decontaminated_dropped,
            disagreement_fresh_count=0,
        )
        return selected_anchor, stats

    if not clean_anchor:
        selected_fresh = clean_fresh[:max_total]
        stats = dict(
            fresh_available=len(clean_fresh),
            anchor_available=0,
            fresh_selected=len(selected_fresh),
            anchor_selected=0,
            actual_fresh_ratio=1.0 if selected_fresh else 0.0,
            decontaminated_dropped=decontaminated_dropped,
            disagreement_fresh_count=disagreement_fresh_count,
        )
        return selected_fresh, stats

    target_total = min(max_total, len(clean_fresh) + len(clean_anchor))
    max_fresh_quota = max(1, int(round(target_total * ratio))) if ratio > 0 else 0
    selected_fresh = clean_fresh[:max_fresh_quota]
    if ratio > 0 and ratio < 1.0 and len(selected_fresh) < max_fresh_quota:
        proportional_anchor = max(1, int(round(len(selected_fresh) * (1.0 - ratio) / ratio)))
        anchor_quota = min(len(clean_anchor), proportional_anchor)
    else:
        anchor_quota = min(len(clean_anchor), max(0, target_total - len(selected_fresh)))

    selected_anchor = clean_anchor[:anchor_quota]
    combined = selected_fresh + selected_anchor
    rng.shuffle(combined)
    total = len(combined) or 1
    stats = dict(
        fresh_available=len(clean_fresh),
        anchor_available=len(clean_anchor),
        fresh_selected=len(selected_fresh),
        anchor_selected=len(selected_anchor),
        actual_fresh_ratio=round(len(selected_fresh) / total, 4),
        decontaminated_dropped=decontaminated_dropped,
        disagreement_fresh_count=disagreement_fresh_count,
    )
    return combined, stats


class TraceToJevDatasetBridge:
    """Reusable bridge translating Harness Rollout reports into replay-mixed JEV datasets."""

    def __init__(
        self,
        *,
        fresh_ratio: float = 0.70,
        max_fresh_records: int = 256,
        decontamination_guard: DecontaminationGuard | None = None,
        no_jev_solved_ids: Sequence[str] | set[str] | frozenset[str] = (),
        no_jev_baseline_tasks: Mapping[str, Mapping[str, object]] | None = None,
        disagreement_weight: int = 3,
        hard_failure_weight: int = 1,
        enable_cost_aware_rewards: bool = False,
        efficiency_reward_coef: float = 0.35,
        disagreement_penalty: float = 0.50,
        rescue_bonus: float = 0.30,
    ) -> None:
        self.fresh_ratio = float(fresh_ratio)
        self.max_fresh_records = int(max_fresh_records)
        self.decontamination_guard = decontamination_guard
        self.no_jev_solved_ids = tuple(str(x) for x in no_jev_solved_ids)
        self.no_jev_baseline_tasks = no_jev_baseline_tasks
        self.disagreement_weight = int(disagreement_weight)
        self.hard_failure_weight = int(hard_failure_weight)
        self.enable_cost_aware_rewards = bool(enable_cost_aware_rewards)
        self.efficiency_reward_coef = float(efficiency_reward_coef)
        self.disagreement_penalty = float(disagreement_penalty)
        self.rescue_bonus = float(rescue_bonus)

    def build_dataset(
        self,
        *,
        rollout_report: dict | None = None,
        extra_fresh_records: Sequence[dict] = (),
        anchor_records: Sequence[dict] = (),
        max_total: int = 1024,
        seed_key: str = "trace-bridge",
    ) -> tuple[list[dict], dict]:
        extracted: list[dict] = []
        if rollout_report is not None:
            extracted.extend(
                extract_decision_records_from_rollout(
                    rollout_report,
                    max_records=self.max_fresh_records,
                    no_jev_solved_ids=self.no_jev_solved_ids,
                    no_jev_baseline_tasks=self.no_jev_baseline_tasks,
                    disagreement_weight=self.disagreement_weight,
                    hard_failure_weight=self.hard_failure_weight,
                    enable_cost_aware_rewards=self.enable_cost_aware_rewards,
                    efficiency_reward_coef=self.efficiency_reward_coef,
                    disagreement_penalty=self.disagreement_penalty,
                    rescue_bonus=self.rescue_bonus,
                )
            )
        if extra_fresh_records:
            extracted.extend(list(extra_fresh_records))
        return mix_trace_and_anchor_pool(
            fresh_records=extracted,
            anchor_records=anchor_records,
            fresh_ratio=self.fresh_ratio,
            max_total=max_total,
            seed_key=seed_key,
            decontamination_guard=self.decontamination_guard,
        )
