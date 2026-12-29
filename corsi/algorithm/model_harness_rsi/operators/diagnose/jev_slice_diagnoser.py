"""Blinded JEV slice diagnoser emitting structured data-mixture, stage, or weight-merge plans."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from corsi.algorithm.model_harness_rsi.model_data import (
    compute_blind_slice_diagnostics,
    extract_decision_records_from_rollout,
)
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.model_rsi import ModelRef
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding, OperatorContext, ScopeView
from corsi.substrate.configuration import fields, integer, text


def _load_no_jev_baseline_tasks(baseline_path: str | None) -> dict[str, dict]:
    if not baseline_path:
        return {}
    p = Path(str(baseline_path))
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if isinstance(data, dict) and isinstance(data.get("tasks"), dict):
        return {str(tid): dict(info) for tid, info in data["tasks"].items() if isinstance(info, dict)}
    return {}


def _load_no_jev_solved_ids(baseline_path: str | None) -> list[str]:
    if not baseline_path:
        return []
    p = Path(str(baseline_path))
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    if isinstance(data, dict):
        if isinstance(data.get("solved_ids"), list):
            return sorted(str(x) for x in data["solved_ids"])
        if isinstance(data.get("tasks"), dict):
            return sorted(
                str(tid)
                for tid, info in data["tasks"].items()
                if isinstance(info, dict) and float(info.get("exact_match", 0.0)) >= 0.5
            )
    return []


class JevSliceDiagnoser(DiagnoseOperator):
    """Blinded evidence analyzer synthesizing Piccolo KL/flip guards, Self-HPO never_solved, and CoEvo-RSI TIMR."""

    retry_safe = True
    provided_plan_formats = ("model_rsi_plan.v1",)

    @classmethod
    def normalize_config(cls, config: dict, *, base_dir) -> dict:
        cfg = fields(
            config,
            dict(
                detect_overfit_warning=True,
                min_slice_support=1,
                history_enabled=False,
                merge_after_promoted_count=3,
                prefer_merge_method="ties_merge",
                enable_trace_bridge=True,
                max_trace_bridge_samples=128,
                no_jev_baseline_path=None,
                disagreement_weight=3,
                hard_failure_weight=2,
                enable_cost_aware_rewards=False,
                efficiency_reward_coef=0.35,
                disagreement_penalty=0.50,
                rescue_bonus=0.30,
                objective="Optimize per-slice decision accuracy and calibration without regressions.",
            ),
        )
        if not isinstance(cfg["detect_overfit_warning"], bool):
            raise ValueError("detect_overfit_warning must be boolean")
        if not isinstance(cfg["history_enabled"], bool):
            raise ValueError("history_enabled must be boolean")
        if not isinstance(cfg["enable_trace_bridge"], bool):
            raise ValueError("enable_trace_bridge must be boolean")
        if not isinstance(cfg["enable_cost_aware_rewards"], bool):
            raise ValueError("enable_cost_aware_rewards must be boolean")
        integer(cfg["min_slice_support"], "min_slice_support", 1)
        integer(cfg["merge_after_promoted_count"], "merge_after_promoted_count", 2)
        integer(cfg["max_trace_bridge_samples"], "max_trace_bridge_samples", 1)
        integer(cfg["disagreement_weight"], "disagreement_weight", 1)
        integer(cfg["hard_failure_weight"], "hard_failure_weight", 1)
        if cfg["no_jev_baseline_path"] is not None:
            text(cfg["no_jev_baseline_path"], "no_jev_baseline_path")
        if cfg["prefer_merge_method"] not in ("ties_merge", "linear_merge"):
            raise ValueError("prefer_merge_method must be 'ties_merge' or 'linear_merge'")
        text(cfg["objective"], "objective")
        return cfg

    def __init__(
        self,
        *,
        detect_overfit_warning: bool = True,
        min_slice_support: int = 1,
        history_enabled: bool = False,
        merge_after_promoted_count: int = 3,
        prefer_merge_method: str = "ties_merge",
        enable_trace_bridge: bool = True,
        max_trace_bridge_samples: int = 128,
        no_jev_baseline_path: str | None = None,
        disagreement_weight: int = 3,
        hard_failure_weight: int = 2,
        enable_cost_aware_rewards: bool = False,
        efficiency_reward_coef: float = 0.35,
        disagreement_penalty: float = 0.50,
        rescue_bonus: float = 0.30,
        objective: str = "Optimize per-slice decision accuracy and calibration without regressions.",
    ) -> None:
        self.detect_overfit_warning = bool(detect_overfit_warning)
        self.min_slice_support = int(min_slice_support)
        self.history_enabled = bool(history_enabled)
        self.merge_after_promoted_count = int(merge_after_promoted_count)
        self.prefer_merge_method = prefer_merge_method
        self.enable_trace_bridge = bool(enable_trace_bridge)
        self.max_trace_bridge_samples = int(max_trace_bridge_samples)
        self.no_jev_baseline_path = no_jev_baseline_path
        self.disagreement_weight = int(disagreement_weight)
        self.hard_failure_weight = int(hard_failure_weight)
        self.enable_cost_aware_rewards = bool(enable_cost_aware_rewards)
        self.efficiency_reward_coef = float(efficiency_reward_coef)
        self.disagreement_penalty = float(disagreement_penalty)
        self.rescue_bonus = float(rescue_bonus)
        self.objective = objective

    def diagnose(
        self,
        parent: ScopeView,
        rollout: dict,
        ctx: OperatorContext,
    ) -> DiagnosisReport:
        # Phase 1 (ADE Blinded Evidence): inspect objective Train rollout without prior hypothesis bias.
        previous_rollouts: list[dict] = []
        if ctx.state is not None:
            try:
                summaries = ctx.state.train_evaluations(limit=5)
                if callable(getattr(ctx.state, "train_report", None)):
                    for summary in reversed(summaries):
                        eval_id = summary.get("evaluation_id") if isinstance(summary, dict) else None
                        if not eval_id:
                            continue
                        report = ctx.state.train_report(str(eval_id))
                        if isinstance(report, dict):
                            previous_rollouts.append(report)
                else:
                    previous_rollouts = [dict(row) for row in summaries if isinstance(row, dict)]
            except Exception:
                previous_rollouts = []

        rows = compute_blind_slice_diagnostics(
            rollout,
            previous_rollouts=previous_rollouts,
            min_slice_support=self.min_slice_support,
            detect_overfit_warning=self.detect_overfit_warning,
        )
        slice_summary = {row.slice_key: round(row.accuracy, 6) for row in rows}
        rmetrics = rollout.get("metrics") or {}
        overall_acc = float(
            rmetrics.get(
                "hard_accuracy",
                rmetrics.get("correct", rmetrics.get("score", rmetrics.get("f1", 0.0))),
            )
        )

        visible_paths = set(parent.files)
        model_paths = (
            "model/checkpoint_ref.json",
            "recipe/data_mixture.yaml",
            "recipe/synthesis_requests.yaml",
            "recipe/train_stage.yaml",
        )
        editable_targets = [path for path in model_paths if path in visible_paths]

        current_mixture: dict[str, float] = {}
        if "recipe/data_mixture.yaml" in parent.files:
            loaded_mix = yaml.safe_load(parent.files["recipe/data_mixture.yaml"].decode("utf-8")) or {}
            if isinstance(loaded_mix, dict):
                raw_w = loaded_mix.get("weights", loaded_mix)
                if isinstance(raw_w, dict):
                    current_mixture = {str(k): float(v) for k, v in raw_w.items() if isinstance(v, (int, float))}

        parent_ref = None
        if "model/checkpoint_ref.json" in parent.files:
            parent_ref = ModelRef.from_bytes(parent.files["model/checkpoint_ref.json"])

        # Adjust mixture weights from objective slice diagnostics:
        proposed_weights: dict[str, float] = {}
        synthesis_targets: list[dict] = []
        findings: list[DiagnosticFinding] = []

        for row in rows:
            short_key = row.slice_key.removeprefix("category:")
            base_w = float(current_mixture.get(short_key, current_mixture.get(row.slice_key, 1.0)))
            if row.overfit_warning:
                # Piccolo lesson: KL fell while discrete accuracy regressed -> throttle over-exposed slice!
                new_w = max(0.25, round(base_w * 0.65, 4))
            elif row.accuracy < 0.70 or row.flipped_pass_to_fail:
                deficit = max(0.1, 1.0 - row.accuracy)
                new_w = min(5.0, round(base_w * (1.0 + 1.2 * deficit), 4))
            else:
                new_w = round(base_w, 4)
            proposed_weights[short_key] = new_w

            if row.never_solved_ids:
                synthesis_targets.append(
                    dict(
                        slice_key=short_key,
                        never_solved_count=len(row.never_solved_ids),
                        sample_task_ids=list(row.never_solved_ids[:5]),
                    )
                )

            bad_tasks = tuple((list(row.flipped_pass_to_fail) + list(row.never_solved_ids))[:6])
            if bad_tasks or row.overfit_warning or row.interface_mismatch_rate > 0.0:
                obs = (
                    f"{row.slice_key}: acc={row.accuracy:.3f} (delta={row.delta_accuracy:+.3f}), "
                    f"kl={row.mean_kl_loss:.3f}, timr={row.interface_mismatch_rate:.3f}, "
                    f"overfit_warning={row.overfit_warning}"
                )
                hyp = (
                    "Throttle over-exposed slice weight to recover discrete decision boundary"
                    if row.overfit_warning
                    else f"Upweight {short_key} to {new_w} and reinforce persistent failure patterns"
                )
                findings.append(
                    DiagnosticFinding(
                        observation=obs,
                        hypothesis=hyp,
                        task_ids=bad_tasks,
                        paths=tuple(editable_targets),
                        components=(short_key,),
                        insufficient_evidence="",
                    )
                )

        # Phase 2: Decide stage (`jev_ce_sft` -> `jev_candidate_rl` -> `ties_merge`/`linear_merge`).
        recommended_action = "train"
        recommended_method = "jev_ce_sft"
        merge_base_model_id: str | None = None
        merge_sources: list[list[object]] = []

        if overall_acc >= 0.62 and any(r.never_solved_ids for r in rows):
            recommended_method = "jev_candidate_rl"

        if ctx.model_catalog is not None:
            all_entries = ctx.model_catalog.list_entries(promoted_only=False)
            with_blobs = [e for e in all_entries if e.model_ref.blob_sha256 is not None]
            has_local_dir_seed = bool(
                all_entries
                and all_entries[0].model_ref.blob_sha256 is None
                and all_entries[0].model_ref.lineage_op == "seed"
                and Path(all_entries[0].model_ref.base_model).is_dir()
            )
            promoted_blobs = [e for e in with_blobs if e.promoted]
            if len(promoted_blobs) >= self.merge_after_promoted_count and len(with_blobs) >= 2:
                base_entry = all_entries[0] if has_local_dir_seed else with_blobs[0]
                weak_slices = tuple(r.slice_key for r in sorted(rows, key=lambda item: item.accuracy)[:3])
                complementary = ctx.model_catalog.select_complementary(
                    weak_slices, top_k=min(3, len(with_blobs)), include_unpromoted=True
                )
                specialists = []
                for entry in complementary:
                    if (
                        entry.model_ref.model_id != base_entry.model_ref.model_id
                        and entry.model_ref.blob_sha256 is not None
                    ):
                        specialists.append(entry)
                if not specialists:
                    specialists = [e for e in with_blobs if e.model_ref.model_id != base_entry.model_ref.model_id][:2]
                if len(specialists) == 1 and base_entry.model_ref.format == "peft_lora":
                    # Include base LoRA too when no separate non-LoRA seed exists.
                    specialists = [base_entry, specialists[0]]
                if specialists:
                    recommended_action = "merge"
                    recommended_method = self.prefer_merge_method
                    merge_base_model_id = base_entry.model_ref.model_id
                    alpha_each = round(1.0 / len(specialists), 4)
                    merge_sources = [[e.model_ref.model_id, alpha_each] for e in specialists]

        no_jev_baseline_tasks = _load_no_jev_baseline_tasks(self.no_jev_baseline_path)
        no_jev_solved_ids = _load_no_jev_solved_ids(self.no_jev_baseline_path)
        no_jev_set = set(no_jev_solved_ids)
        disagreement_task_ids: list[str] = []
        if no_jev_set:
            for item in rollout.get("items") or ():
                tid = str(item.get("task_id") or "")
                if tid in no_jev_set:
                    sc = item.get("scores") or {}
                    em = float(sc.get("exact_match", sc.get("correct", sc.get("hard_accuracy", 0.0))))
                    if em < 0.5:
                        disagreement_task_ids.append(tid)

        trace_bridge_samples: list[dict] = []
        if self.enable_trace_bridge:
            trace_bridge_samples = extract_decision_records_from_rollout(
                rollout,
                max_records=self.max_trace_bridge_samples,
                no_jev_solved_ids=no_jev_solved_ids,
                no_jev_baseline_tasks=no_jev_baseline_tasks,
                disagreement_weight=self.disagreement_weight,
                hard_failure_weight=self.hard_failure_weight,
                enable_cost_aware_rewards=self.enable_cost_aware_rewards,
                efficiency_reward_coef=self.efficiency_reward_coef,
                disagreement_penalty=self.disagreement_penalty,
                rescue_bonus=self.rescue_bonus,
            )

        if self.enable_cost_aware_rewards and recommended_action == "train" and trace_bridge_samples:
            recommended_method = "jev_candidate_rl"

        plan_envelope = dict(
            format="model_rsi_plan.v1",
            action=recommended_action,
            method=recommended_method,
            parent_model_id=parent_ref.model_id if parent_ref else "seed",
            overall_train_accuracy=round(overall_acc, 6),
            slice_scores_summary=slice_summary,
            slice_diagnostics=[r.to_dict() for r in rows],
            proposed_mixture_weights=proposed_weights,
            synthesis_requests=synthesis_targets,
            merge_base_model_id=merge_base_model_id,
            merge_sources=merge_sources,
            no_jev_solved_ids=no_jev_solved_ids,
            disagreement_task_ids=sorted(disagreement_task_ids),
            disagreement_count=len(disagreement_task_ids),
            trace_bridge_samples=trace_bridge_samples,
            trace_bridge_count=len(trace_bridge_samples),
        )
        if ctx.record is not None:
            ctx.record("jev-slice-diagnosis", plan_envelope)

        summary_lines = [
            f"Blinded JEV slice diagnosis across {len(rows)} slices (overall train accuracy={overall_acc:.3f}).",
            f"Recommended action: `{recommended_action}` via `{recommended_method}`.",
        ]
        for row in rows:
            summary_lines.append(
                f"- `{row.slice_key}`: acc={row.accuracy:.3f}, kl={row.mean_kl_loss:.3f}, "
                f"never_solved={len(row.never_solved_ids)}, overfit_warning={row.overfit_warning}"
            )
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary="\n".join(summary_lines),
            findings=tuple(findings),
            plan=json.dumps(plan_envelope, sort_keys=True, ensure_ascii=False),
        )
