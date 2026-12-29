"""Fast pre-Gate filter probing probability validity (TIMR=0) and latency on a Train subset."""

from __future__ import annotations

import math

from corsi.contracts.interfaces import FilterOperator
from corsi.contracts.model_rsi import ModelRef
from corsi.contracts.models import Decision, FileChange, OperatorContext, ScopeView
from corsi.substrate.configuration import fields, integer, number


class JevProbAndLatencyGuard(FilterOperator):
    """Self-HPO `fire_gate` style live probe screening broken probability distributions or slow models."""

    retry_safe = True
    execution_mode = "in_process"

    @classmethod
    def normalize_config(cls, config: dict, *, base_dir) -> dict:
        cfg = fields(
            config,
            dict(
                probe_task_count=32,
                prob_sum_tolerance=0.005,
                max_p95_latency_ms=500.0,
                max_interface_mismatch_rate=0.0,
            ),
        )
        integer(cfg["probe_task_count"], "probe_task_count", 1)
        number(cfg["prob_sum_tolerance"], "prob_sum_tolerance")
        number(cfg["max_p95_latency_ms"], "max_p95_latency_ms")
        number(cfg["max_interface_mismatch_rate"], "max_interface_mismatch_rate", inclusive=True)
        return cfg

    def __init__(
        self,
        *,
        probe_task_count: int = 32,
        prob_sum_tolerance: float = 0.005,
        max_p95_latency_ms: float = 500.0,
        max_interface_mismatch_rate: float = 0.0,
    ) -> None:
        self.probe_task_count = int(probe_task_count)
        self.prob_sum_tolerance = float(prob_sum_tolerance)
        self.max_p95_latency_ms = float(max_p95_latency_ms)
        self.max_interface_mismatch_rate = float(max_interface_mismatch_rate)

    def check(
        self,
        parent: ScopeView,
        candidate: ScopeView,
        diff: tuple[FileChange, ...],
        rollout: dict,
        ctx: OperatorContext,
        *,
        candidate_report: dict | None = None,
    ) -> Decision:
        if "model/checkpoint_ref.json" not in candidate.files:
            return Decision(False, "Missing model/checkpoint_ref.json in candidate workspace")
        try:
            cand_ref = ModelRef.from_bytes(candidate.files["model/checkpoint_ref.json"])
        except Exception as exc:
            return Decision(False, f"Invalid ModelRef JSON: {exc}")

        if cand_ref.blob_sha256 is None and cand_ref.lineage_op != "seed":
            return Decision(False, "Non-seed candidate ModelRef lacks blob_sha256")

        if candidate_report is None:
            if isinstance(rollout, dict) and rollout.get("snapshot_id") == candidate.snapshot_id:
                candidate_report = rollout
            else:
                return Decision(True, f"ModelRef {cand_ref.model_id} validated without active probe")
        probe_report = candidate_report
        train_items = list(probe_report.get("items") or ())
        probe_ids = tuple(str(item["task_id"]) for item in train_items[: self.probe_task_count])
        if not probe_ids:
            return Decision(True, f"ModelRef {cand_ref.model_id} validated (empty probe set)")
        graded = [i for i in train_items[: self.probe_task_count] if i.get("status") == "graded"]
        if len(graded) != len(probe_ids):
            return Decision(
                False,
                f"Candidate failed probe execution ({len(graded)}/{len(probe_ids)} graded)",
            )

        invalid_count = 0
        latencies: list[float] = []
        for item in graded:
            scores = item.get("scores") or {}
            if float(scores.get("interface_valid", 1.0)) < 0.999:
                invalid_count += 1
            lat = float(scores.get("latency_ms", 0.0))
            if math.isfinite(lat):
                latencies.append(lat)

        timr = invalid_count / len(graded)
        if timr > self.max_interface_mismatch_rate:
            return Decision(
                False,
                f"Interface mismatch rate {timr:.3f} exceeds {self.max_interface_mismatch_rate:.3f}",
            )

        p95_latency = 0.0
        if latencies:
            ordered = sorted(latencies)
            idx = min(len(ordered) - 1, max(0, int(math.ceil(0.95 * len(ordered))) - 1))
            p95_latency = ordered[idx]
            if p95_latency > self.max_p95_latency_ms:
                return Decision(
                    False,
                    f"Probe p95 latency {p95_latency:.2f}ms exceeds {self.max_p95_latency_ms:.2f}ms",
                )

        acc = float((probe_report.get("metrics") or {}).get("hard_accuracy", 0.0))
        return Decision(
            True,
            f"Probe passed: model={cand_ref.model_id}; probe_acc={acc:.3f}; p95_ms={p95_latency:.2f}",
        )

    def run(self, request, ctx) -> Decision:
        """Orthogonal ModelRef + rollout metric screening without ``ctx.probe``."""
        candidate = request.candidate
        if "model/checkpoint_ref.json" not in candidate.files:
            return Decision(False, "Missing model/checkpoint_ref.json in candidate workspace", action="reject")
        try:
            cand_ref = ModelRef.from_bytes(candidate.files["model/checkpoint_ref.json"])
        except Exception as exc:
            return Decision(False, f"Invalid ModelRef JSON: {exc}", action="reject")
        if cand_ref.blob_sha256 is None and cand_ref.lineage_op != "seed":
            return Decision(False, "Non-seed candidate ModelRef lacks blob_sha256", action="reject")
        candidate_report = getattr(request, "candidate_report", None)
        rollout = getattr(request, "rollout", None)
        report = candidate_report if candidate_report is not None else getattr(rollout, "report", rollout)
        items = list(report.get("items") or ()) if isinstance(report, dict) else []
        if items and (candidate_report is not None or report.get("snapshot_id") == candidate.snapshot_id):
            return self._check_items(cand_ref.model_id, items)
        if ctx.state is not None:
            try:
                rec = ctx.state.record(candidate.snapshot_id)
            except KeyError:
                rec = None
            if rec is not None and rec.train_metrics:
                timr = rec.train_metrics.get("interface_mismatch_rate")
                if timr is not None and float(timr) > self.max_interface_mismatch_rate:
                    return Decision(False, f"Interface mismatch rate {timr:.3f} exceeds limit", action="reject")
                p95 = rec.train_metrics.get("p95_latency_ms")
                if p95 is not None and float(p95) > self.max_p95_latency_ms:
                    return Decision(False, f"Probe p95 latency {p95:.2f}ms exceeds limit", action="reject")
        return Decision(True, f"ModelRef {cand_ref.model_id} validated without active probe", action="accept")

    def _check_items(self, model_id: str, items: list[dict]) -> Decision:
        window = items[: self.probe_task_count] if self.probe_task_count > 0 else items
        graded = [item for item in window if item.get("status") == "graded"]
        if not window or len(graded) != len(window):
            return Decision(
                False,
                f"Candidate failed probe execution ({len(graded)}/{len(window)} graded)",
                action="reject",
            )
        invalid_count = 0
        latencies: list[float] = []
        for item in graded:
            scores = item.get("scores") or {}
            if float(scores.get("interface_valid", 1.0)) < 0.999:
                invalid_count += 1
            lat = float(scores.get("latency_ms", 0.0))
            if math.isfinite(lat):
                latencies.append(lat)
        timr = invalid_count / len(graded)
        if timr > self.max_interface_mismatch_rate:
            return Decision(
                False,
                f"Interface mismatch rate {timr:.3f} exceeds {self.max_interface_mismatch_rate:.3f}",
                action="reject",
            )
        if latencies:
            ordered = sorted(latencies)
            idx = min(len(ordered) - 1, max(0, int(math.ceil(0.95 * len(ordered))) - 1))
            p95_latency = ordered[idx]
            if p95_latency > self.max_p95_latency_ms:
                return Decision(
                    False,
                    f"Probe p95 latency {p95_latency:.2f}ms exceeds {self.max_p95_latency_ms:.2f}ms",
                    action="reject",
                )
        return Decision(True, f"ModelRef {model_id} passed orthogonal screening", action="accept")
