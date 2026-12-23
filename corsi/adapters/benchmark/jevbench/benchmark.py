"""Benchmark adapter for HarnessJevBench & DataJevBench fast-decision evaluation (`S_05`)."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from corsi.contracts.benchmark import prepared_benchmark
from corsi.substrate.configuration import ConfigurationError, fields, integer, text

HARNESS_JEV_CATEGORIES: tuple[str, ...] = (
    "tool_selection",
    "model_routing",
    "context_compression",
    "permission_boundary",
    "premature_stop_guard",
    "error_recovery",
)
DATA_JEV_CATEGORIES: tuple[str, ...] = (
    "operator_ordering",
    "missing_field_clarification",
    "pii_redaction_check",
    "schema_consistency",
    "dedup_threshold",
    "quality_score_calibration",
)


def _normalize_target_probs(raw_item: dict, n_cands: int) -> list[float]:
    raw_probs = raw_item.get("target_probs")
    if isinstance(raw_probs, list) and len(raw_probs) == n_cands:
        vals = [max(0.0, float(p)) for p in raw_probs]
        total = sum(vals)
        if total > 0:
            return [v / total for v in vals]
    gold = int(raw_item.get("gold_index", 0)) % max(1, n_cands)
    dist = [0.0] * n_cands
    dist[gold] = 1.0
    return dist


def _normalize_official_record(row: dict, *, default_split: str | None = None) -> list[dict]:
    """Expand official `HarnessJevBench` / `DataJevBench` rows into canonical benchmark items."""
    # 1. Already in canonical/synthetic format (`candidates`+`target_probs`, or non-official prompt)
    is_official_harness = isinstance(row.get("questions"), dict) and isinstance(row.get("labels"), dict)
    is_official_data = (
        "state" in row and isinstance(row.get("question"), dict) and "labels" in row and "expected" in row
    )
    is_already_canonical = (
        not is_official_harness
        and not is_official_data
        and (
            ("candidates" in row and "target_probs" in row)
            or not ("state" in row and isinstance(row.get("question"), dict))
        )
    )
    if is_already_canonical:
        copied = dict(row)
        if default_split is not None:
            copied["split"] = default_split
        return [copied]

    # 2. Official HarnessJevBench row: {id, state, questions: {qid: q}, labels: {qid: {label_type, value}}, metadata}
    if isinstance(row.get("questions"), dict) and isinstance(row.get("labels"), dict):
        out: list[dict] = []
        base_id = str(row.get("id") or "hjb")
        meta = dict(row.get("metadata") or {})
        category = str(
            meta.get("category") or meta.get("family") or meta.get("slice") or meta.get("scenario") or "harness_jev"
        )
        for qid, q_obj in row["questions"].items():
            label_info = row["labels"].get(qid) or {}
            q_type = str(q_obj.get("type", "choice"))
            if q_type == "noul":
                candidates = ["no", "yes"]
                if label_info.get("label_type") == "soft":
                    p_yes = float(label_info.get("value", 0.5))
                    target_probs = [1.0 - p_yes, p_yes]
                else:
                    gold_yes = bool(label_info.get("value", False))
                    target_probs = [0.0, 1.0] if gold_yes else [1.0, 0.0]
            elif q_type == "score":
                crit = list(q_obj.get("criteria") or [])
                candidates = [str(i) for i in range(len(crit))]
                val = label_info.get("value")
                if label_info.get("label_type") == "soft" and isinstance(val, dict):
                    target_probs = [float(val.get(k, 0.0)) for k in candidates]
                else:
                    gold_idx = int(val) if val is not None else 0
                    target_probs = [1.0 if i == gold_idx else 0.0 for i in range(len(candidates))]
            else:
                crit = q_obj.get("criteria") or {}
                order = list(q_obj.get("option_order") or (crit.keys() if isinstance(crit, dict) else []))
                candidates = [str(k) for k in order]
                val = label_info.get("value")
                if label_info.get("label_type") == "soft" and isinstance(val, dict):
                    target_probs = [float(val.get(k, 0.0)) for k in candidates]
                else:
                    gold_key = str(val)
                    target_probs = [1.0 if c == gold_key else 0.0 for c in candidates]
            out.append(
                {
                    "task_id": f"{base_id}::{qid}" if len(row["questions"]) > 1 else base_id,
                    "split": default_split or str(row.get("split") or "test"),
                    "state": row["state"],
                    "question": q_obj,
                    "prompt": str(q_obj.get("instructions") or ""),
                    "candidates": candidates,
                    "decision_type": q_type,
                    "category": category,
                    "target_probs": target_probs,
                    "label_type": str(label_info.get("label_type", "hard")),
                }
            )
        return out

    # 3. Official DataJevBench row: {id, family, state, question, labels, expected, provenance}
    q_obj = dict(row["question"])
    q_type = str(q_obj.get("type", "choice"))
    candidates = [str(x) for x in (row.get("labels") or [])]
    if not candidates and q_type == "score":
        candidates = [str(i) for i in range(len(q_obj.get("criteria") or []))]
    expected = str(row.get("expected", ""))
    target_probs = [1.0 if c == expected else 0.0 for c in candidates]
    prov = dict(row.get("provenance") or {})
    category = str(prov.get("subset") or row.get("family") or "data_jev")
    return [
        {
            "task_id": str(row.get("id") or "djb"),
            "split": default_split or str(row.get("split") or "test"),
            "state": row["state"],
            "question": q_obj,
            "prompt": str(q_obj.get("instructions") or ""),
            "candidates": candidates,
            "decision_type": q_type,
            "category": category,
            "target_probs": target_probs,
            "label_type": "hard",
        }
    ]


def _load_jsonl_or_json(path: Path) -> list[dict]:
    if path.is_dir():
        official_records = path / "benchmark" / "records.jsonl"
        if official_records.is_file():
            return _load_jsonl_or_json(official_records)
        rows: list[dict] = []
        for child in sorted(path.glob("*.json*")):
            rows.extend(_load_jsonl_or_json(child))
        return rows
    content = path.read_text(encoding="utf-8").strip()
    if not content:
        return []
    if path.suffix == ".jsonl":
        return [json.loads(line) for line in content.splitlines() if line.strip()]
    parsed = json.loads(content)
    if isinstance(parsed, dict) and "items" in parsed:
        return list(parsed["items"])
    if isinstance(parsed, list):
        return parsed
    raise ValueError(f"Unsupported JEV dataset format in {path}")


class HarnessAndDataJevBenchmark:
    """Three-split JEV benchmark scoring hard accuracy, TV distance, KL loss, TIMR, and latency."""

    metering = "none"
    no_model = True
    grading_timeout = 10.0
    retry_safe = True
    grader_id = "jev-systemone-grader-v1"
    runtime_id = "jev-systemone-runtime-v1"

    def __init__(self, *, prob_sum_tolerance=0.005, private_answers=None):
        self.prob_sum_tolerance = prob_sum_tolerance
        self._private_answers = private_answers

    metrics = {
        "hard_accuracy": dict(
            unit="fraction",
            direction="maximize",
            aggregation="mean",
            zero_is_failure=True,
        ),
        "soft_tv_distance": dict(
            unit="distance",
            direction="minimize",
            aggregation="mean",
            zero_is_failure=False,
        ),
        "kl_loss": dict(
            unit="nats",
            direction="minimize",
            aggregation="mean",
            zero_is_failure=False,
        ),
        "interface_valid": dict(
            unit="fraction",
            direction="maximize",
            aggregation="mean",
            zero_is_failure=True,
        ),
        "latency_ms": dict(
            unit="ms",
            direction="minimize",
            aggregation="mean",
            zero_is_failure=False,
        ),
    }
    failure_scores = dict(
        hard_accuracy=0.0,
        soft_tv_distance=1.0,
        kl_loss=10.0,
        interface_valid=0.0,
        latency_ms=10000.0,
    )

    @classmethod
    def resolve_config(cls, config: dict, *, base_dir: Path) -> dict:
        cfg = fields(
            config,
            dict(
                official_harness_jev_root=None,
                official_data_jev_root=None,
                splits=None,
                prob_sum_tolerance=0.005,
            ),
            ("dev_pool_manifest",),
        )
        base = Path(base_dir)
        cfg["dev_pool_manifest"] = str((base / text(cfg["dev_pool_manifest"], "dev_pool_manifest")).resolve())
        for opt_key in ("official_harness_jev_root", "official_data_jev_root"):
            if cfg[opt_key] is not None:
                cfg[opt_key] = str((base / text(cfg[opt_key], opt_key)).resolve())
        if cfg["splits"] is not None:
            sp = fields(cfg["splits"], dict(train=None, val=None, test=None))
            for k in ("train", "val", "test"):
                if sp[k] is not None:
                    integer(sp[k], f"splits.{k}", 0)
            cfg["splits"] = sp
        else:
            cfg.pop("splits", None)
        return cfg

    @classmethod
    def prepare(cls, config: dict, context) -> dict:
        manifest_path = Path(config["dev_pool_manifest"])
        if not manifest_path.exists():
            raise ConfigurationError("dev_pool_manifest", f"Missing {manifest_path}")
        raw_dev: list[dict] = []
        for row in _load_jsonl_or_json(manifest_path):
            raw_dev.extend(_normalize_official_record(row))

        raw_test: list[dict] = []
        for root_key in ("official_harness_jev_root", "official_data_jev_root"):
            if config.get(root_key):
                root_path = Path(config[root_key])
                if root_path.exists():
                    for row in _load_jsonl_or_json(root_path):
                        raw_test.extend(_normalize_official_record(row, default_split="test"))

        all_rows = list(raw_dev) + raw_test
        if not all_rows:
            raise ValueError("JEV benchmark dataset contains no items")

        explicit_splits = config.get("splits") or {}
        has_preset_splits = any(r.get("split") in ("train", "val", "test") for r in raw_dev)
        assigned: list[tuple[str, dict]] = []
        if has_preset_splits:
            counts = {"train": 0, "val": 0, "test": 0}
            for row in all_rows:
                sp = str(row.get("split", "train"))
                if sp not in ("train", "val", "test"):
                    sp = "train"
                limit = explicit_splits.get(sp)
                count = counts.get(sp, 0)
                if limit is not None and count >= int(limit):
                    continue
                counts[sp] = count + 1
                assigned.append((sp, row))
        else:
            n_train = int(explicit_splits.get("train") or max(1, int(len(raw_dev) * 0.65)))
            n_val = int(explicit_splits.get("val") or max(1, len(raw_dev) - n_train))
            for idx, row in enumerate(raw_dev):
                if idx < n_train:
                    assigned.append(("train", row))
                elif idx < n_train + n_val:
                    assigned.append(("val", row))
                else:
                    assigned.append(("test", row))
            for row in raw_test:
                assigned.append(("test", row))

        tasks = []
        private_answers: dict[str, dict] = {}
        seen_ids: set[str] = set()
        for idx, (split, row) in enumerate(assigned):
            task_id = str(row.get("task_id") or row.get("sample_id") or f"{split}-jev-{idx:05d}")
            if task_id in seen_ids:
                task_id = f"{task_id}-{idx}"
            seen_ids.add(task_id)

            candidates = list(row.get("candidates") or ["A", "B", "C", "D"])
            decision_type = str(row.get("decision_type", "choice"))
            category = str(row.get("category") or row.get("slice_key") or "general")
            prompt = str(row.get("prompt") or row.get("question") or "")
            target_probs = _normalize_target_probs(row, len(candidates))
            gold_index = max(range(len(target_probs)), key=target_probs.__getitem__)

            public_input = dict(
                prompt=prompt,
                candidates=candidates,
                decision_type=decision_type,
                category=category,
            )
            if "state" in row and "question" in row:
                public_input["state"] = row["state"]
                public_input["question"] = row["question"]
            content_id = hashlib.sha256(
                json.dumps(
                    dict(public=public_input, target_probs=target_probs),
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()[:32]
            tasks.append(
                dict(
                    task_id=task_id,
                    content_id=content_id,
                    split=split,
                    public_input=public_input,
                    repetition=0,
                    seed=None,
                )
            )
            private_answers[task_id] = dict(
                gold_index=gold_index,
                target_probs=target_probs,
                category=category,
                decision_type=decision_type,
            )

        private_ref = context.write_json("private/jevbench/private_answers.json", private_answers)

        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=[],
            private_artifacts=[private_ref],
            grader_id=cls.grader_id,
            runtime_id=cls.runtime_id,
            metrics=cls.metrics,
            failure_scores=cls.failure_scores,
            execution=dict(protocol="jev_systemone_v1"),
            grading=dict(prob_sum_tolerance=float(config.get("prob_sum_tolerance", 0.005))),
        )

    @classmethod
    def create(cls, prepared, context):
        return cls(
            prob_sum_tolerance=prepared["conditions"]["grading"]["prob_sum_tolerance"],
            private_answers=json.loads(context.read_artifact(prepared["private_artifacts"][0])),
        )

    def grade(self, task, output: dict, *, timeout: float) -> dict:
        truth = self._private_answers.get(task.task_id)
        if truth is None:
            raise KeyError(f"Missing private grading reference for {task.task_id!r}")
        raw_out = output["payload"]
        if not isinstance(raw_out, dict):
            raw_out = {}
        probs = raw_out.get("probabilities")
        candidates = list(task.public_input.get("candidates") or [])
        n_cands = len(candidates)
        target_q: list[float] = list(truth["target_probs"])
        gold_idx = int(truth["gold_index"])

        valid_interface = (
            isinstance(probs, list)
            and len(probs) == n_cands
            and n_cands > 0
            and all(isinstance(p, (int, float)) and math.isfinite(p) and p >= -1e-6 for p in probs)
            and abs(sum(float(p) for p in probs) - 1.0) <= self.prob_sum_tolerance
        )
        if valid_interface:
            clean_p = [max(0.0, float(p)) for p in probs]
            norm_s = sum(clean_p) or 1.0
            clean_p = [p / norm_s for p in clean_p]
            pred_idx = int(raw_out.get("predicted_index", max(range(n_cands), key=clean_p.__getitem__)))
            if not (0 <= pred_idx < n_cands):
                pred_idx = max(range(n_cands), key=clean_p.__getitem__)
            hard_acc = 1.0 if pred_idx == gold_idx else 0.0
            tv_dist = 0.5 * sum(abs(p - q) for p, q in zip(clean_p, target_q, strict=False))
            eps = 1e-6
            kl = sum(q * math.log(max(q, eps) / max(p, eps)) for q, p in zip(target_q, clean_p, strict=False) if q > 0)
        else:
            hard_acc = 0.0
            tv_dist = 1.0
            kl = 10.0

        latency_ms = float(raw_out.get("latency_ms", float(output.get("elapsed", 0.0)) * 1000.0))
        scores = dict(
            hard_accuracy=hard_acc,
            soft_tv_distance=tv_dist,
            kl_loss=kl,
            interface_valid=1.0 if valid_interface else 0.0,
            latency_ms=max(0.0, latency_ms),
        )
        # Sanitized public_feedback exposes category & calibration stats without gold answers!
        public_feedback = dict(
            category=truth["category"],
            decision_type=truth["decision_type"],
            hard_accuracy=hard_acc,
            kl_loss=kl,
            soft_tv_distance=tv_dist,
            interface_valid=1.0 if valid_interface else 0.0,
        )
        return dict(
            scores=scores,
            artifacts=[],
            public_feedback=public_feedback,
        )

    def aggregate(self, scores: list[dict]) -> dict:
        if not scores:
            return {}
        n = len(scores)
        return {metric_name: sum(float(row[metric_name]) for row in scores) / n for metric_name in self.metrics}
