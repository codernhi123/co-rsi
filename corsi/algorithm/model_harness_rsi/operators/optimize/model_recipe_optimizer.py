"""Optimize operator updating data mixtures, synthesizing hard slices, and invoking TrainerAdapter."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import random
from pathlib import Path

import yaml

from corsi.algorithm.model_harness_rsi.model_data import TraceToJevDatasetBridge
from corsi.contracts.interfaces import CandidateWorkspace, OptimizeOperator
from corsi.contracts.model_rsi import ModelRef, TrainRecipeConfig
from corsi.contracts.models import DiagnosisReport, OperatorContext
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.substrate.configuration import fields, integer, number


def _load_pool_records(candidate: CandidateWorkspace) -> list[dict]:
    visible = set(candidate.list_paths())
    for rel in ("data_pool/train_pool.jsonl", "data_pool/train_pool.json"):
        if rel in visible:
            raw = candidate.read_bytes(rel).decode("utf-8").strip()
            if not raw:
                continue
            if rel.endswith(".jsonl"):
                return [json.loads(line) for line in raw.splitlines() if line.strip()]
            parsed = json.loads(raw)
            return list(parsed["items"] if isinstance(parsed, dict) and "items" in parsed else parsed)
    if "data_pool/pool_index_summary.json" in visible:
        meta = json.loads(candidate.read_bytes("data_pool/pool_index_summary.json").decode("utf-8"))
        ext_path = meta.get("external_pool_path")
        if ext_path and Path(ext_path).is_file():
            p = Path(ext_path)
            content = p.read_text(encoding="utf-8").strip()
            if p.suffix == ".jsonl":
                return [json.loads(line) for line in content.splitlines() if line.strip()]
            parsed = json.loads(content)
            return list(parsed["items"] if isinstance(parsed, dict) and "items" in parsed else parsed)
        if isinstance(meta.get("seed_samples"), list):
            return list(meta["seed_samples"])
    return []


def _compile_weighted_dataset(
    pool_records: list[dict],
    mixture_weights: dict[str, float],
    *,
    max_samples: int,
    seed_key: str = "default",
    extra_priority_slices: dict[str, int] | None = None,
) -> list[dict]:
    if not pool_records or max_samples <= 0:
        return []

    buckets: dict[str, list[dict]] = {}
    for row in pool_records:
        cat = str(row.get("category") or row.get("slice_key") or "general").removeprefix("category:")
        buckets.setdefault(cat, []).append(row)

    seed_int = int.from_bytes(hashlib.sha256(seed_key.encode("utf-8")).digest()[:8], "big")
    rng = random.Random(seed_int)
    priority_boosts = extra_priority_slices or {}

    def _effective_weight(cat: str) -> float:
        base_w = float(mixture_weights.get(cat, mixture_weights.get(f"category:{cat}", 1.0)))
        boost = min(1.5, 0.25 * float(priority_boosts.get(cat, 0)))
        return max(0.05, base_w + boost)

    # Small pool fast path (preserves full pool + repeat semantics for unit/integration suites).
    estimated_total = sum(
        len(rows) * (max(1, min(5, int(round(_effective_weight(cat))))) if _effective_weight(cat) >= 0.5 else 1)
        for cat, rows in buckets.items()
    )
    if estimated_total <= max_samples:
        compiled: list[dict] = []
        for cat in sorted(buckets):
            rows = list(buckets.get(cat, ()))
            rng.shuffle(rows)
            weight = _effective_weight(cat)
            repeats = max(1, min(5, int(round(weight))))
            for idx, row in enumerate(rows):
                if weight < 0.5 and (idx % 2 == 1):
                    continue
                for rep in range(repeats):
                    copied = dict(row)
                    if rep > 0:
                        copied["sample_id"] = f"{copied.get('sample_id', len(compiled))}#w{rep}"
                    compiled.append(copied)
        rng.shuffle(compiled)
        return compiled[:max_samples]

    # Large pool stratified sampling path (prevents front-of-file categories from starving later tiers).
    cats = sorted(buckets)
    weights = {cat: _effective_weight(cat) for cat in cats}
    total_w = sum(weights.values()) or 1.0

    # Allocate per-category quota proportionally, guaranteeing >= 1 sample per non-empty bucket when possible.
    quotas: dict[str, int] = {}
    for cat in cats:
        raw_q = int(round(max_samples * (weights.get(cat, 0.0) / total_w)))
        quotas[cat] = max(1, raw_q) if max_samples >= len(cats) else raw_q

    # Adjust rounding drift to match max_samples closely.
    total_q = sum(quotas.values())
    if total_q > max_samples:
        for cat in sorted(cats, key=lambda c: quotas.get(c, 0), reverse=True):
            if total_q <= max_samples:
                break
            reducible = max(0, quotas.get(cat, 0) - (1 if max_samples >= len(cats) else 0))
            cut = min(reducible, total_q - max_samples)
            quotas[cat] = quotas.get(cat, 0) - cut
            total_q -= cut
    elif total_q < max_samples:
        for cat in sorted(cats, key=lambda c: weights.get(c, 0.0), reverse=True):
            if total_q >= max_samples:
                break
            add = min(max_samples - total_q, max(1, len(buckets.get(cat, ())) - quotas.get(cat, 0)))
            quotas[cat] = quotas.get(cat, 0) + add
            total_q += add

    compiled = []
    for cat in cats:
        q = quotas.get(cat, 0)
        if q <= 0:
            continue
        rows = list(buckets.get(cat, ()))
        rng.shuffle(rows)
        for i in range(q):
            src = rows[i % len(rows)]
            copied = dict(src)
            rep = i // len(rows)
            if rep > 0:
                copied["sample_id"] = f"{copied.get('sample_id', i)}#w{rep}"
            compiled.append(copied)

    rng.shuffle(compiled)
    return compiled[:max_samples]


def _extract_json_array(text: str) -> list[dict]:
    stripped = text.strip()
    if "```" in stripped:
        for block in stripped.split("```"):
            cand = block.strip()
            if cand.startswith("json"):
                cand = cand[4:].strip()
            if cand.startswith("["):
                stripped = cand
                break
    start = stripped.find("[")
    end = stripped.rfind("]")
    if start == -1 or end <= start:
        return []
    parsed = json.loads(stripped[start:end + 1])
    return [row for row in parsed if isinstance(row, dict)] if isinstance(parsed, list) else []


def _synthesize_or_mine_hard_samples(
    *,
    pool_records: list[dict],
    synthesis_requests: list[dict],
    max_samples: int,
    ctx: OperatorContext,
) -> tuple[list[dict], dict]:
    if not synthesis_requests or max_samples <= 0:
        return [], dict(mode="skipped", requested=0, added=0)

    target_slices = [
        str(req.get("slice_key") or "").removeprefix("category:") for req in synthesis_requests if req.get("slice_key")
    ]
    target_slices = [s for s in target_slices if s]
    if not target_slices:
        return [], dict(mode="skipped", requested=0, added=0)

    # Path A: Live Worker LLM synthesis when ctx.llm is bound.
    if ctx.llm is not None:
        exemplars: dict[str, list[dict]] = {s: [] for s in target_slices}
        for row in pool_records:
            cat = str(row.get("category") or row.get("slice_key") or "general").removeprefix("category:")
            if cat in exemplars and len(exemplars[cat]) < 2:
                exemplars[cat].append(
                    dict(
                        category=cat,
                        prompt=str(row.get("prompt") or "")[:400],
                        candidates=list(row.get("candidates") or [])[:6],
                        gold_index=int(row.get("gold_index", 0)),
                    )
                )
        per_slice_cap = max(1, min(16, max_samples // max(1, len(target_slices))))
        sys_msg = (
            "You synthesize clean, unambiguous decision training items for an agent/data router. "
            "Return ONLY a JSON array of objects with keys: category, prompt, "
            "candidates (2-6 strings), gold_index (int)."
        )
        user_msg = json.dumps(
            dict(
                target_slices=target_slices,
                items_per_slice=per_slice_cap,
                exemplars=exemplars,
            ),
            ensure_ascii=False,
        )
        try:
            messages = [
                dict(role="system", content=sys_msg),
                dict(role="user", content=user_msg),
            ]
            if callable(getattr(ctx.llm, "invoke", None)):
                response = asyncio.run(ctx.llm.invoke(messages=messages))
            else:
                response = ctx.llm.ask(f"{sys_msg}\n\n{user_msg}")
            content = (
                response
                if isinstance(response, str)
                else response.get("content")
                if isinstance(response, dict)
                else getattr(response, "content", "")
            )
            parsed = _extract_json_array(str(content or ""))
            valid_items: list[dict] = []
            for idx, item in enumerate(parsed):
                cands = item.get("candidates")
                prompt = item.get("prompt")
                if not isinstance(prompt, str) or not prompt.strip():
                    continue
                if not isinstance(cands, list) or len(cands) < 2:
                    continue
                gold = int(item.get("gold_index", 0))
                if not (0 <= gold < len(cands)):
                    continue
                cat = str(item.get("category") or target_slices[0]).removeprefix("category:")
                valid_items.append(
                    dict(
                        sample_id=f"synth-{ctx.call_id.replace(':', '-')}-{idx}",
                        category=cat,
                        decision_type=str(item.get("decision_type") or "choice"),
                        prompt=prompt.strip(),
                        candidates=[str(c) for c in cands],
                        gold_index=gold,
                        source="worker_llm_synthesis",
                    )
                )
                if len(valid_items) >= max_samples:
                    break
            if valid_items:
                return valid_items, dict(
                    mode="worker_llm",
                    requested=len(target_slices) * per_slice_cap,
                    added=len(valid_items),
                    slices=target_slices,
                )
        except Exception as exc:
            # Degrade gracefully to reservoir mining so GPU training never aborts on transient LLM errors.
            fallback_reason = f"{type(exc).__name__}: {exc}"
        else:
            fallback_reason = "empty_worker_synthesis"
    else:
        fallback_reason = "no_worker_model_bound"

    # Path B: Reservoir hard-slice mining fallback (prioritize soft-calibrated / non-Tier-1 examples).
    seed_int = int.from_bytes(hashlib.sha256(f"{ctx.call_id}:mine".encode()).digest()[:8], "big")
    rng = random.Random(seed_int)
    slice_pools: dict[str, list[dict]] = {s: [] for s in target_slices}
    for row in pool_records:
        cat = str(row.get("category") or row.get("slice_key") or "general").removeprefix("category:")
        if cat in slice_pools:
            slice_pools[cat].append(row)

    mined: list[dict] = []
    quota_per_slice = max(1, min(64, max_samples // max(1, len(target_slices))))
    for s in target_slices:
        rows = list(slice_pools.get(s) or [])
        if not rows:
            continue
        rng.shuffle(rows)
        # Prefer Tier 2/3 or soft-labeled samples first.
        rows.sort(
            key=lambda r: (
                0 if str(r.get("tier", "")) in ("tier2", "tier3") else 1,
                0 if r.get("label_type") == "soft" else 1,
            )
        )
        for j, r in enumerate(rows[:quota_per_slice]):
            copied = dict(r)
            copied["sample_id"] = f"{copied.get('sample_id', j)}#mine-{ctx.call_id.replace(':', '-')}"
            copied["source"] = "reservoir_hard_mining"
            mined.append(copied)
            if len(mined) >= max_samples:
                break
        if len(mined) >= max_samples:
            break

    return mined, dict(
        mode="reservoir_mining_fallback",
        reason=fallback_reason,
        requested=len(target_slices) * quota_per_slice,
        added=len(mined),
        slices=target_slices,
    )


class ModelRecipeOptimizer(OptimizeOperator):
    """Mutates training recipe files inside Scope and invokes managed `ctx.trainer`."""

    retry_safe = True
    required_capabilities = ("trainer",)

    @classmethod
    def normalize_config(cls, config: dict, *, base_dir) -> dict:
        cfg = fields(
            config,
            dict(
                allow_weight_space_merge=True,
                max_synthesized_samples_per_round=2000,
                max_samples_per_train_run=60000,
                trace_bridge_fresh_ratio=0.70,
            ),
        )
        if not isinstance(cfg["allow_weight_space_merge"], bool):
            raise ValueError("allow_weight_space_merge must be boolean")
        integer(cfg["max_synthesized_samples_per_round"], "max_synthesized_samples_per_round", 0)
        integer(cfg["max_samples_per_train_run"], "max_samples_per_train_run", 1)
        number(cfg["trace_bridge_fresh_ratio"], "trace_bridge_fresh_ratio", inclusive=True)
        if not 0.0 <= float(cfg["trace_bridge_fresh_ratio"]) <= 1.0:
            raise ValueError("trace_bridge_fresh_ratio must be in [0.0, 1.0]")
        return cfg

    def __init__(
        self,
        *,
        allow_weight_space_merge: bool = True,
        max_synthesized_samples_per_round: int = 2000,
        max_samples_per_train_run: int = 60000,
        trace_bridge_fresh_ratio: float = 0.70,
    ) -> None:
        self.allow_weight_space_merge = bool(allow_weight_space_merge)
        self.max_synthesized_samples_per_round = int(max_synthesized_samples_per_round)
        self.max_samples_per_train_run = int(max_samples_per_train_run)
        self.trace_bridge_fresh_ratio = float(trace_bridge_fresh_ratio)

    def optimize(
        self,
        candidate: CandidateWorkspace,
        diagnosis: DiagnosisReport,
        ctx: OperatorContext,
    ) -> None:
        if ctx.trainer is None:
            raise InvalidOperatorOutput("ModelRecipeOptimizer requires a bound TrainerAdapter")
        if not diagnosis.plan:
            raise InvalidOperatorOutput("ModelRecipeOptimizer requires a structured model_rsi_plan.v1")
        try:
            plan = json.loads(diagnosis.plan)
        except json.JSONDecodeError as exc:
            raise InvalidOperatorOutput(f"Invalid diagnosis plan JSON: {exc}") from exc
        if not isinstance(plan, dict) or plan.get("format") != "model_rsi_plan.v1":
            raise InvalidOperatorOutput("Expected diagnosis plan format 'model_rsi_plan.v1'")

        visible = set(candidate.list_paths())
        if "model/checkpoint_ref.json" not in visible:
            raise InvalidOperatorOutput("Workspace lacks model/checkpoint_ref.json")
        parent_ref = ModelRef.from_bytes(candidate.read_bytes("model/checkpoint_ref.json"))

        stage_cfg_raw: dict = {}
        if "recipe/train_stage.yaml" in visible:
            stage_cfg_raw = yaml.safe_load(candidate.read_bytes("recipe/train_stage.yaml").decode("utf-8")) or {}

        action = str(plan.get("action", "train"))
        method = str(plan.get("method") or stage_cfg_raw.get("method") or "jev_ce_sft")
        if action == "merge" and not self.allow_weight_space_merge:
            action = "train"
            method = "jev_ce_sft"

        gen_suffix = ctx.call_id.replace(":", "-")
        output_model_id = f"{parent_ref.base_model.split('/')[-1].lower()}-{gen_suffix}"
        slice_hint = {
            str(k): float(v)
            for k, v in dict(plan.get("slice_scores_summary") or {}).items()
            if isinstance(v, (int, float)) and math.isfinite(v)
        }

        mixture_weights = {
            str(k): float(v)
            for k, v in dict(plan.get("proposed_mixture_weights") or {}).items()
            if isinstance(v, (int, float))
        }
        if candidate.access("recipe/data_mixture.yaml") == "editable":
            candidate.write_bytes(
                "recipe/data_mixture.yaml",
                yaml.safe_dump(dict(weights=mixture_weights), sort_keys=True).encode("utf-8"),
            )
        if candidate.access("recipe/synthesis_requests.yaml") == "editable":
            candidate.write_bytes(
                "recipe/synthesis_requests.yaml",
                yaml.safe_dump(
                    dict(requests=list(plan.get("synthesis_requests") or [])),
                    sort_keys=True,
                ).encode("utf-8"),
            )

        if action == "merge" and ctx.model_catalog is not None and plan.get("merge_sources"):

            def _resolvable(ref: ModelRef) -> bool:
                return ref.blob_sha256 is not None or (bool(ref.base_model) and Path(ref.base_model).is_dir())

            merge_pairs: list[tuple[str, float]] = []
            resolved_parents: list[ModelRef] = []
            base_id = plan.get("merge_base_model_id")
            base_entry = ctx.model_catalog.get(str(base_id)) if isinstance(base_id, str) and base_id else None
            if base_entry is None:
                all_resolvable = [e for e in ctx.model_catalog.list_entries() if _resolvable(e.model_ref)]
                base_entry = all_resolvable[0] if all_resolvable else None
            if base_entry is not None and _resolvable(base_entry.model_ref):
                resolved_parents.append(base_entry.model_ref)
            seen_parent_ids = {ref.model_id for ref in resolved_parents}
            for item in plan["merge_sources"]:
                src_id, alpha = str(item[0]), float(item[1])
                entry = ctx.model_catalog.get(src_id)
                if entry is not None and _resolvable(entry.model_ref):
                    if entry.model_ref.model_id not in seen_parent_ids:
                        resolved_parents.append(entry.model_ref)
                        seen_parent_ids.add(entry.model_ref.model_id)
                    merge_pairs.append((entry.model_ref.model_id, alpha))
            if len(resolved_parents) >= 2 and merge_pairs:
                recipe_cfg = TrainRecipeConfig(
                    method="linear_merge" if method == "linear_merge" else "ties_merge",
                    finetune_type="merge_only",
                    merge_sources=tuple(merge_pairs),
                    ties_density=float(stage_cfg_raw.get("ties_density", 0.5)),
                )
                if candidate.access("recipe/train_stage.yaml") == "editable":
                    candidate.write_bytes(
                        "recipe/train_stage.yaml",
                        yaml.safe_dump(recipe_cfg.to_dict(), sort_keys=True).encode("utf-8"),
                    )
                result = ctx.trainer.merge(
                    parent_refs=tuple(resolved_parents),
                    recipe_config=recipe_cfg,
                    output_model_id=output_model_id,
                    slice_scores_hint=slice_hint,
                )
                candidate.write_bytes("model/checkpoint_ref.json", result.model_ref.to_bytes())
                if ctx.record is not None:
                    ctx.record("optimize-merge-result", result.to_dict())
                return

        # Standard training path (`jev_ce_sft`, `jev_candidate_rl`, `causal_sft`, etc.):
        pool_records = _load_pool_records(candidate)
        trace_samples = list(plan.get("trace_bridge_samples") or [])
        if "data_pool/harness_traces.jsonl" in visible:
            raw_traces = candidate.read_bytes("data_pool/harness_traces.jsonl").decode("utf-8").strip()
            for line in raw_traces.splitlines():
                if line.strip():
                    trace_samples.append(json.loads(line))

        bridge_samples: list[dict] = []
        if trace_samples:
            no_jev_solved_ids = set(plan.get("no_jev_solved_ids") or ())
            bridge = TraceToJevDatasetBridge(
                fresh_ratio=self.trace_bridge_fresh_ratio,
                no_jev_solved_ids=no_jev_solved_ids,
            )
            bridge_samples, bridge_stats = bridge.build_dataset(
                extra_fresh_records=trace_samples,
                anchor_records=pool_records,
                max_total=min(self.max_samples_per_train_run, max(len(trace_samples) * 3, 24)),
                seed_key=f"{ctx.call_id}:trace-bridge",
            )
            if ctx.record is not None:
                ctx.record("optimize-trace-bridge", bridge_stats)

        synthesis_requests = list(plan.get("synthesis_requests") or [])
        priority_slices = {
            str(req.get("slice_key") or "").removeprefix("category:"): int(req.get("never_solved_count", 1))
            for req in synthesis_requests
            if req.get("slice_key")
        }
        synth_budget = min(
            self.max_synthesized_samples_per_round,
            max(1, self.max_samples_per_train_run // 5),
        )
        extra_samples, synth_stats = _synthesize_or_mine_hard_samples(
            pool_records=pool_records,
            synthesis_requests=synthesis_requests,
            max_samples=synth_budget,
            ctx=ctx,
        )
        if ctx.record is not None:
            ctx.record("optimize-synthesis", synth_stats)

        reserved_budget = len(bridge_samples) + len(extra_samples)
        base_budget = max(0, self.max_samples_per_train_run - reserved_budget)
        compiled = (
            _compile_weighted_dataset(
                pool_records,
                mixture_weights,
                max_samples=base_budget,
                seed_key=ctx.call_id,
                extra_priority_slices=priority_slices,
            )
            if base_budget > 0 and pool_records
            else []
        )
        if bridge_samples:
            compiled = (bridge_samples + compiled)[: self.max_samples_per_train_run]
        if extra_samples:
            compiled = (compiled + extra_samples)[: self.max_samples_per_train_run]
        if not compiled:
            raise InvalidOperatorOutput("No training pool records available for ModelRecipeOptimizer")

        merged_stage = dict(stage_cfg_raw)
        merged_stage["method"] = (
            method if method not in ("linear_merge", "ties_merge") else str(stage_cfg_raw.get("method", "jev_ce_sft"))
        )
        if merged_stage.get("finetune_type") == "merge_only":
            merged_stage["finetune_type"] = (
                "lora" if parent_ref.format == "peft_lora" or int(merged_stage.get("lora_rank", 0) or 0) > 0 else "full"
            )
        merged_stage.pop("merge_sources", None)
        recipe_cfg = TrainRecipeConfig.from_dict(merged_stage)

        if candidate.access("recipe/train_stage.yaml") == "editable":
            candidate.write_bytes(
                "recipe/train_stage.yaml",
                yaml.safe_dump(recipe_cfg.to_dict(), sort_keys=True).encode("utf-8"),
            )

        result = ctx.trainer.train(
            parent_ref=parent_ref,
            records=compiled,
            recipe_config=recipe_cfg,
            output_model_id=output_model_id,
            slice_scores_hint=slice_hint,
        )
        candidate.write_bytes("model/checkpoint_ref.json", result.model_ref.to_bytes())
        if ctx.record is not None:
            ctx.record("optimize-train-result", result.to_dict())
