# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Construct the next proposal input directly from archived Train results."""

import json
import random

from corsi.algorithm.opro.config import TEXT_PLAN
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport, EditTask
from corsi.orchestration.operator.shared.evidence import public_task_evidence
from corsi.substrate.configuration import fields, integer


class OPROHistoryDiagnoser(DiagnoseOperator):
    provided_plan_formats = (TEXT_PLAN,)
    execution_mode = "in_process"
    retry_safe = True
    train_only_context = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, dict(history_limit=20, few_shot_size=3))
        integer(result["history_limit"], "history_limit", 1)
        integer(result["few_shot_size"], "few_shot_size", 0)
        return result

    def __init__(self, history_limit=20, few_shot_size=3):
        self.history_limit = history_limit
        self.few_shot_size = few_shot_size

    def run(self, request, ctx):
        """Build an EditTask from Train-scored RunState history (never reads val_scores)."""
        if ctx.state is None:
            return super().run(request, ctx)
        direction = str(ctx.config.get("direction") or "maximize")
        sign = 1.0 if direction == "maximize" else -1.0
        primary_metric = ctx.config.get("primary_metric")
        focus_paths = tuple(getattr(request, "focus_paths", ()) or ())
        notes = getattr(request, "stage_notes", None) or {}
        public_inputs = getattr(request, "train_inputs", None) or {}
        rollout_obj = getattr(request, "rollout", None)
        rollout = getattr(rollout_obj, "report", rollout_obj)
        has_opro_payload = (
            isinstance(notes, dict)
            and isinstance(rollout, dict)
            and bool(notes.get("baseline_texts") and public_inputs)
        )
        if has_opro_payload:
            explicit_history = notes.get("scored_history")
            if isinstance(explicit_history, list) and explicit_history:
                rows = [dict(row) for row in explicit_history]
            else:
                eval_map = notes.get("evaluation_ids") or {}
                rows = []
                for rec in ctx.state.records(tiers=("retained", "scratch")):
                    score = None
                    if rec.train_metrics and isinstance(primary_metric, str) and primary_metric in rec.train_metrics:
                        score = float(rec.train_metrics[primary_metric])
                    elif rec.train_metrics:
                        raw_score = next(iter(rec.train_metrics.values()), None)
                        if raw_score is not None:
                            score = float(raw_score)
                    elif rec.train_task_scores:
                        score = sum(rec.train_task_scores.values()) / len(rec.train_task_scores)
                    if score is None:
                        continue
                    eval_id = eval_map.get(rec.snapshot_id)
                    if eval_id is None and rec.snapshot_id not in eval_map:
                        continue
                    view = ctx.state.view(rec.snapshot_id)
                    texts = {path: view.files[path].decode("utf-8") for path in focus_paths if path in view.files}
                    rows.append(
                        dict(
                            snapshot_id=rec.snapshot_id,
                            evaluation_id=eval_id,
                            texts=texts,
                            score=score,
                        )
                    )
            best = sorted(rows, key=lambda row: -sign * row["score"])[: self.history_limit]
            best.sort(key=lambda row: sign * row["score"])
            task_ids = sorted(public_inputs)
            sampled = random.Random(ctx.config.get("seed", 0)).sample(
                task_ids, min(self.few_shot_size, len(task_ids))
            )
            examples = public_task_evidence(
                [item for item in rollout.get("items") or () if item["task_id"] in sampled],
                public_inputs,
            )
            for example in examples:
                for output in example["outputs"]:
                    output.pop("trace", None)
            data = dict(
                primary_metric=primary_metric,
                direction=direction,
                conditions_id=rollout.get("conditions_id"),
                baseline_texts=notes["baseline_texts"],
                history=best,
                examples=examples,
            )
            return EditTask(focus_paths=focus_paths, instruction=json.dumps(data, ensure_ascii=False))
        scored_entries: list[tuple[float, str, str]] = []
        for rec in ctx.state.records(tiers=("retained", "scratch")):
            score = None
            if rec.train_task_scores:
                score = sum(rec.train_task_scores.values()) / len(rec.train_task_scores)
            elif rec.train_metrics:
                raw_score = (
                    rec.train_metrics.get(primary_metric)
                    if isinstance(primary_metric, str) and primary_metric in rec.train_metrics
                    else next(iter(rec.train_metrics.values()))
                )
                if raw_score is not None:
                    score = float(raw_score)
            if score is None:
                continue
            view = ctx.state.view(rec.snapshot_id)
            candidate_paths = focus_paths if focus_paths else tuple(sorted(view.files))
            excerpt_parts: list[str] = []
            for path in candidate_paths[:2]:
                raw = view.files.get(path)
                if raw is None:
                    continue
                excerpt_parts.append(raw.decode("utf-8", "replace").strip()[:200])
            excerpt = " | ".join(excerpt_parts) or rec.intent or rec.snapshot_id
            scored_entries.append((float(score), rec.snapshot_id, excerpt))
        scored_entries.sort(key=lambda item: -sign * item[0])
        top_entries = scored_entries[: self.history_limit]
        top_entries.sort(key=lambda item: sign * item[0])
        lines = ["Propose an improved prompt using ascending Train history:"]
        for score, snap_id, excerpt in top_entries:
            lines.append(f"- score={score:.4f} ({snap_id[:12]}): {excerpt}")
        insights = ctx.state.insights(focus_paths=focus_paths, limit=5)
        for insight in insights:
            lines.append(f"- insight({insight.kind}): {insight.summary}")
        instruction = "\n".join(lines)
        return EditTask(focus_paths=focus_paths, instruction=instruction)

    def diagnose(
        self,
        parent,
        rollout,
        ctx,
        *,
        scored_texts=(),
        public_train_inputs=None,
        baseline_texts=None,
    ):
        if public_train_inputs is None or baseline_texts is None:
            raise ValueError("OPROHistoryDiagnoser requires public_train_inputs and baseline_texts")
        direction = ctx.config["direction"]
        sign = 1 if direction == "maximize" else -1
        rows = list(scored_texts)
        best = sorted(rows, key=lambda row: -sign * row["score"])[: self.history_limit]
        best.sort(key=lambda row: sign * row["score"])
        public_inputs = public_train_inputs
        task_ids = sorted(public_inputs)
        sampled = random.Random(ctx.config["seed"]).sample(task_ids, min(self.few_shot_size, len(task_ids)))
        examples = public_task_evidence(
            [item for item in rollout["items"] if item["task_id"] in sampled], public_inputs
        )
        for example in examples:
            for output in example["outputs"]:
                output.pop("trace", None)
        data = dict(
            primary_metric=ctx.config["primary_metric"],
            direction=direction,
            conditions_id=rollout["conditions_id"],
            baseline_texts=baseline_texts,
            history=best,
            examples=examples,
        )
        return DiagnosisReport(parent.snapshot_id, json.dumps(data, ensure_ascii=False))
