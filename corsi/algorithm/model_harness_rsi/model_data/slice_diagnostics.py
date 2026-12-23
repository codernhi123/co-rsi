"""Blinded per-slice diagnostic signals combining discrete flips, never-solved tracking, KL, and TIMR."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass


@dataclass(frozen=True, kw_only=True)
class SliceDiagnosticRow:
    """Objective per-slice report card computed before consulting any prior plan hypothesis."""

    slice_key: str
    sample_count: int
    accuracy: float
    delta_accuracy: float
    flipped_pass_to_fail: tuple[str, ...] = ()
    flipped_fail_to_pass: tuple[str, ...] = ()
    never_solved_ids: tuple[str, ...] = ()
    mean_kl_loss: float = 0.0
    delta_kl_loss: float = 0.0
    mean_tv_distance: float = 0.0
    interface_mismatch_rate: float = 0.0
    overfit_warning: bool = False

    def to_dict(self) -> dict:
        payload = asdict(self)
        payload["flipped_pass_to_fail"] = list(self.flipped_pass_to_fail)
        payload["flipped_fail_to_pass"] = list(self.flipped_fail_to_pass)
        payload["never_solved_ids"] = list(self.never_solved_ids)
        return payload


def _extract_item_fields(item: dict) -> tuple[str, float, float, float, float]:
    scores = item.get("scores") or {}
    fb = item.get("public_feedback") or {}
    category = str(fb.get("category") or scores.get("category") or "general")
    slice_key = category if category.startswith("category:") else f"category:{category}"
    acc = float(
        scores.get(
            "hard_accuracy",
            scores.get("score", scores.get("correct", scores.get("f1", 0.0))),
        )
    )
    kl = float(scores.get("kl_loss", fb.get("kl_loss", 0.0)))
    tv = float(scores.get("soft_tv_distance", fb.get("soft_tv_distance", 0.0)))
    valid = float(scores.get("interface_valid", fb.get("interface_valid", 1.0)))
    return slice_key, acc, kl, tv, valid


def summarize_slice_scores(report: dict) -> dict[str, float]:
    buckets: dict[str, list[float]] = {}
    for item in report.get("items") or ():
        if item.get("status") != "graded":
            continue
        slice_key, acc, _, _, _ = _extract_item_fields(item)
        buckets.setdefault(slice_key, []).append(acc)
    return {k: sum(vals) / len(vals) for k, vals in sorted(buckets.items()) if vals}


def compute_blind_slice_diagnostics(
    rollout: dict,
    *,
    previous_rollouts: Sequence[dict] = (),
    min_slice_support: int = 1,
    detect_overfit_warning: bool = True,
) -> tuple[SliceDiagnosticRow, ...]:
    """Compute objective slice metrics blinded to prior plan assumptions."""
    baseline_rollout = previous_rollouts[-1] if previous_rollouts else None
    prev_by_task: dict[str, tuple[float, float]] = {}
    if baseline_rollout is not None:
        for item in baseline_rollout.get("items") or ():
            if item.get("status") == "graded":
                _, acc, kl, _, _ = _extract_item_fields(item)
                prev_by_task[str(item["task_id"])] = (acc, kl)

    ever_solved: set[str] = set()
    for hist_report in (*previous_rollouts, rollout):
        for item in hist_report.get("items") or ():
            if item.get("status") == "graded":
                _, acc, _, _, _ = _extract_item_fields(item)
                if acc >= 0.5:
                    ever_solved.add(str(item["task_id"]))

    grouped: dict[str, list[tuple[str, float, float, float, float]]] = {}
    for item in rollout.get("items") or ():
        task_id = str(item["task_id"])
        if item.get("status") != "graded":
            grouped.setdefault("category:general", []).append((task_id, 0.0, 10.0, 1.0, 0.0))
            continue
        slice_key, acc, kl, tv, valid = _extract_item_fields(item)
        grouped.setdefault(slice_key, []).append((task_id, acc, kl, tv, valid))

    rows: list[SliceDiagnosticRow] = []
    for slice_key in sorted(grouped):
        entries = grouped.get(slice_key, [])
        if len(entries) < max(1, min_slice_support):
            continue
        n = len(entries)
        acc_mean = sum(e[1] for e in entries) / n
        kl_mean = sum(e[2] for e in entries) / n
        tv_mean = sum(e[3] for e in entries) / n
        timr = sum(1.0 - e[4] for e in entries) / n

        pass_to_fail: list[str] = []
        fail_to_pass: list[str] = []
        never_solved: list[str] = []
        prev_accs: list[float] = []
        prev_kls: list[float] = []

        for task_id, acc, _kl, _tv, _valid in entries:
            if task_id not in ever_solved:
                never_solved.append(task_id)
            if task_id in prev_by_task:
                p_acc, p_kl = prev_by_task[task_id]
                prev_accs.append(p_acc)
                prev_kls.append(p_kl)
                if p_acc >= 0.5 and acc < 0.5:
                    pass_to_fail.append(task_id)
                elif p_acc < 0.5 and acc >= 0.5:
                    fail_to_pass.append(task_id)

        delta_acc = acc_mean - (sum(prev_accs) / len(prev_accs)) if prev_accs else 0.0
        delta_kl = kl_mean - (sum(prev_kls) / len(prev_kls)) if prev_kls else 0.0
        overfit = bool(detect_overfit_warning and prev_accs and delta_kl < -1e-4 and delta_acc < -0.01)
        rows.append(
            SliceDiagnosticRow(
                slice_key=slice_key,
                sample_count=n,
                accuracy=acc_mean,
                delta_accuracy=delta_acc,
                flipped_pass_to_fail=tuple(sorted(pass_to_fail)),
                flipped_fail_to_pass=tuple(sorted(fail_to_pass)),
                never_solved_ids=tuple(sorted(never_solved)),
                mean_kl_loss=kl_mean,
                delta_kl_loss=delta_kl,
                mean_tv_distance=tv_mean,
                interface_mismatch_rate=timr,
                overfit_warning=overfit,
            )
        )
    return tuple(rows)
