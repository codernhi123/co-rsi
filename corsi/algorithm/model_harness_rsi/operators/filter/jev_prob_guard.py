"""Fast pre-Gate filter probing probability validity (TIMR=0) and latency on a Train subset."""

from __future__ import annotations

import math

from corsi.contracts.interfaces import FilterContext, FilterOperator
from corsi.contracts.model_rsi import ModelRef
from corsi.contracts.models import Decision, FileChange, ScopeView
from corsi.substrate.configuration import fields, integer, number


class JevProbAndLatencyGuard(FilterOperator):
    """Self-HPO `fire_gate` style live probe screening broken probability distributions or slow models."""

    retry_safe = True
    required_capabilities = ("probe",)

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
        ctx: FilterContext,
    ) -> Decision:
        if "model/checkpoint_ref.json" not in candidate.files:
            return Decision(False, "Missing model/checkpoint_ref.json in candidate workspace")
        try:
            cand_ref = ModelRef.from_bytes(candidate.files["model/checkpoint_ref.json"])
        except Exception as exc:
            return Decision(False, f"Invalid ModelRef JSON: {exc}")

        if cand_ref.blob_sha256 is None and cand_ref.lineage_op != "seed":
            return Decision(False, "Non-seed candidate ModelRef lacks blob_sha256")

        if ctx.probe is None:
            return Decision(True, f"ModelRef {cand_ref.model_id} validated without active probe")

        train_items = list(rollout.get("items") or ())
        probe_ids = tuple(str(item["task_id"]) for item in train_items[: self.probe_task_count])
        if not probe_ids:
            return Decision(True, f"ModelRef {cand_ref.model_id} validated (empty probe set)")

        probe_report = ctx.probe.run(candidate.snapshot_id, probe_ids)
        graded = [i for i in probe_report.get("items", ()) if i.get("status") == "graded"]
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
