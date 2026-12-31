# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stateless DiagnoseOperator digesting Train episodes into Archive-backed artifacts."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from typing import Any

from corsi.algorithm.wallace.digester.cleaner import Wrapper, load_log_rules
from corsi.algorithm.wallace.digester.database import TaskDatabase
from corsi.algorithm.wallace.digester.digesters import DigesterSwarm
from corsi.algorithm.wallace.digester.trace_adapter import clean_corsi_episode
from corsi.algorithm.wallace.measurement import is_settled_failure_item
from corsi.algorithm.wallace.proposer.model_bridge import BoundChatModel, call_chat_model, error_message
from corsi.algorithm.wallace.surfaces import LAYOUTS, SurfaceError, read_surfaces
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding
from corsi.substrate.configuration import ConfigurationError, fields, integer
from corsi.substrate.metering.llm_meter import BudgetExhausted

logger = logging.getLogger(__name__)


def _find_budget_exhausted(exc: BaseException) -> BudgetExhausted | None:
    if isinstance(exc, BudgetExhausted):
        return exc
    if isinstance(exc, BaseExceptionGroup):
        for sub in exc.exceptions:
            found = _find_budget_exhausted(sub)
            if found is not None:
                return found
    return None


def normalize_digester_options(config: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``wallace_digester`` operator settings."""
    result = fields(
        dict(config),
        {
            "layout": "auto",
            "package_root": "",
            "log_rules": [],
            "digester_concurrency": 8,
            "digester_summary_chars": 5_000,
            "max_transport_retries": 4,
        },
    )
    if result.get("layout") not in LAYOUTS:
        raise ConfigurationError("layout", f"Expected one of {', '.join(LAYOUTS)}")
    rules = result.get("log_rules")
    if isinstance(rules, str):
        result["log_rules"] = [rules] if rules.strip() else []
    elif isinstance(rules, (list, tuple)):
        result["log_rules"] = [str(item) for item in rules if str(item).strip()]
    else:
        raise ConfigurationError("log_rules", "Expected a list of log rule specs")
    for key in ("digester_concurrency", "digester_summary_chars"):
        integer(result.get(key), key, minimum=1)
    integer(result.get("max_transport_retries"), "max_transport_retries", minimum=0)
    return result


class WallaceDigester(DiagnoseOperator):
    """Stateless digester that produces Archive-backed Train episode digests using an ephemeral in-memory DB."""

    train_only_context = True
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        _ = base_dir
        return normalize_digester_options(config)

    def __init__(
        self,
        *,
        layout: str = "auto",
        package_root: str = "",
        log_rules: Sequence[str] = (),
        digester_concurrency: int = 8,
        digester_summary_chars: int = 5_000,
        max_transport_retries: int = 4,
    ) -> None:
        normalized = normalize_digester_options(
            {
                "layout": layout,
                "package_root": package_root,
                "log_rules": list(log_rules),
                "digester_concurrency": digester_concurrency,
                "digester_summary_chars": digester_summary_chars,
                "max_transport_retries": max_transport_retries,
            }
        )
        self.layout: str = str(normalized.get("layout"))
        self.package_root: str = str(normalized.get("package_root") or "")
        self.log_rules: tuple[str, ...] = tuple(normalized.get("log_rules") or ())
        self.digester_concurrency: int = int(normalized.get("digester_concurrency"))
        self.digester_summary_chars: int = int(normalized.get("digester_summary_chars"))
        self.max_transport_retries: int = int(normalized.get("max_transport_retries"))

    def run(self, request, ctx) -> DiagnosisReport:
        parent = getattr(request, "parent", None)
        rollout = getattr(request, "rollout", None)
        report = getattr(rollout, "report", rollout)
        stage_notes = getattr(request, "stage_notes", None)
        extra_inputs = dict(stage_notes) if isinstance(stage_notes, Mapping) else {}
        return self._diagnose_with_inputs(parent, report, ctx, extra_inputs=extra_inputs)

    def diagnose(self, candidate, rollout, ctx) -> DiagnosisReport:
        return self._diagnose_with_inputs(candidate, rollout, ctx, extra_inputs=None)

    def _diagnose_with_inputs(
        self,
        candidate,
        rollout,
        ctx,
        *,
        extra_inputs: Mapping[str, Any] | None,
    ) -> DiagnosisReport:
        inputs = dict(extra_inputs) if extra_inputs is not None else dict(getattr(ctx, "inputs", None) or {})
        parent_id = str(
            getattr(candidate, "snapshot_id", None)
            or (rollout.get("snapshot_id") if isinstance(rollout, Mapping) else None)
            or inputs.get("wallace_parent_snapshot_id")
            or ""
        )
        return asyncio.run(self._run_async(candidate, rollout, ctx, parent_id, inputs=inputs))

    async def _run_async(
        self,
        candidate,
        rollout,
        ctx,
        parent_id: str,
        *,
        inputs: Mapping[str, Any],
    ) -> DiagnosisReport:
        if inputs.get("wallace_batch_file") and inputs.get("wallace_digest_batch") is None:
            raise ValueError("wallace_batch_file is no longer supported; pass wallace_digest_batch inline")
        db = TaskDatabase(":memory:")
        try:
            loaded_rules = load_log_rules(self.log_rules)
            sync_payload = inputs.get("wallace_db_sync")
            if isinstance(sync_payload, Mapping):
                await db.sync_from_payload(sync_payload)

            node_files_map: dict[str, Any] = dict(inputs.get("wallace_node_files") or {})
            candidate_files = getattr(candidate, "files", None)
            if isinstance(candidate_files, Mapping) and candidate_files:
                cand_node_id = str(parent_id or "")
                if cand_node_id and cand_node_id not in node_files_map:
                    node_files_map[cand_node_id] = candidate_files

            allowed_rollout_tasks: set[str] = set()
            if isinstance(rollout, Mapping) and isinstance(rollout.get("items"), Sequence):
                for raw_item in rollout.get("items") or ():
                    if isinstance(raw_item, Mapping) and raw_item.get("task_id"):
                        allowed_rollout_tasks.add(str(raw_item["task_id"]))

            raw_batch = inputs.get("wallace_digest_batch")
            primary_metric = str(inputs.get("wallace_primary_metric") or "")
            if raw_batch is not None:
                if isinstance(raw_batch, (str, bytes)) or not isinstance(raw_batch, Sequence):
                    raise ValueError("wallace_digest_batch must be a sequence of episode mappings")
                batch = list(raw_batch)
            elif isinstance(rollout, Mapping) and isinstance(rollout.get("items"), Sequence):
                # Standard Co-RSI DiagnoseOperator call: derive batch directly from rollout["items"].
                batch = []
                default_node_id = str(parent_id or rollout.get("snapshot_id") or "")
                seen_failed_tasks: set[str] = set()
                rollout_conditions = rollout.get("conditions") if isinstance(rollout.get("conditions"), Mapping) else {}
                for idx, raw_item in enumerate(rollout.get("items") or (), start=1):
                    if not isinstance(raw_item, Mapping):
                        continue
                    tid = str(raw_item.get("task_id") or "")
                    if not tid:
                        continue
                    scores = raw_item.get("scores") if isinstance(raw_item.get("scores"), Mapping) else {}
                    score_val = (
                        scores.get(primary_metric)
                        if primary_metric
                        else (next(iter(scores.values()), None) if scores else None)
                    )
                    is_scored = raw_item.get("status") == "graded" or is_settled_failure_item(
                        rollout_conditions, raw_item
                    )
                    if not is_scored:
                        continue
                    is_passed = isinstance(score_val, (int, float)) and float(score_val) >= 1.0
                    if is_passed:
                        ep_tag = str(raw_item.get("episode_id") or raw_item.get("repetition") or f"rep-{idx}")
                    else:
                        if tid in seen_failed_tasks:
                            continue
                        seen_failed_tasks.add(tid)
                        ep_tag = ""
                    batch.append(
                        {
                            "node_id": default_node_id,
                            "task_id": tid,
                            "passed_episode": ep_tag,
                            "item": dict(raw_item),
                            "conditions": dict(rollout_conditions),
                            "artifacts": dict(raw_item.get("artifacts") or {})
                            if isinstance(raw_item.get("artifacts"), Mapping)
                            else {},
                            "reference_answer": str(raw_item.get("reference_answer") or ""),
                        }
                    )
            else:
                batch = []
            if not batch:
                payload = {"succeeded": [], "failed": []}
                self._record(ctx, payload, [])
                return DiagnosisReport(
                    parent_snapshot_id=parent_id or "wallace",
                    summary="wallace_digester: empty batch",
                    findings=(),
                    plan=json.dumps(payload, ensure_ascii=False),
                )

            named_models = getattr(ctx, "models", None) or {}
            bound_model = (
                (named_models.get("digester") if isinstance(named_models, Mapping) else None)
                or getattr(ctx, "llm", None)
                or getattr(ctx, "model", None)
            )
            if bound_model is None:
                raise RuntimeError("WallaceDigester requires a metered ctx.llm to digest episodes")
            chat_client = BoundChatModel(bound_model)

            async def _chat(messages: list[dict[str, str]]) -> str:
                return await call_chat_model(
                    chat_client,
                    messages,
                    stage="digest",
                    operation_name="wallace_digester",
                    max_retries=self.max_transport_retries,
                )

            raw_wrapper = inputs.get("wallace_wrapper")
            wrapper = (
                Wrapper(
                    prefix=tuple(raw_wrapper.get("prefix") or ()),
                    suffix=tuple(raw_wrapper.get("suffix") or ()),
                )
                if isinstance(raw_wrapper, Mapping)
                else Wrapper()
            )
            concurrency = int(inputs.get("wallace_digester_concurrency") or self.digester_concurrency)
            swarm = DigesterSwarm(
                chat=_chat,
                db_conn=db,
                log_dir=None,
                wrapper=wrapper,
                log_rules=loaded_rules,
                max_calls=max(1, min(concurrency, len(batch))),
                summary_chars=self.digester_summary_chars,
            )

            surfaces_cache: dict[str, Any] = {}

            def _surfaces_for(node_id: str):
                if node_id in surfaces_cache:
                    return surfaces_cache.get(node_id)
                raw_files = node_files_map.get(node_id)
                is_parent_node = not node_id or node_id == str(parent_id or "")
                if not isinstance(raw_files, Mapping) and is_parent_node and isinstance(candidate_files, Mapping):
                    raw_files = candidate_files or None
                if not isinstance(raw_files, Mapping):
                    surfaces_cache[node_id] = None
                    return None
                decoded = {
                    str(path): (val if isinstance(val, bytes) else str(val).encode("utf-8"))
                    for path, val in raw_files.items()
                }
                try:
                    surf = read_surfaces(decoded, package_root=self.package_root, layout=self.layout)
                except SurfaceError:
                    surf = None
                surfaces_cache[node_id] = surf
                return surf

            succeeded: list[dict[str, str]] = []
            failed: list[dict[str, str]] = []
            digest_rows: list[dict[str, str]] = []
            findings: list[DiagnosticFinding] = []

            async def _digest_entry(entry: Any) -> None:
                if not isinstance(entry, Mapping):
                    failed.append(
                        {
                            "node_id": "",
                            "task_id": "",
                            "passed_episode": "",
                            "error": f"TypeError: expected mapping batch entry, got {type(entry).__name__}",
                        }
                    )
                    return
                node_id = str(entry.get("node_id") or "")
                task_id = str(entry.get("task_id") or "")
                passed_episode = str(entry.get("passed_episode") or "")
                item = entry.get("item") if isinstance(entry.get("item"), Mapping) else {}
                artifacts = entry.get("artifacts") if isinstance(entry.get("artifacts"), Mapping) else {}
                ref_ans = str(entry.get("reference_answer") or "")
                item_conditions = entry.get("conditions") if isinstance(entry.get("conditions"), Mapping) else None
                try:
                    cleaned = clean_corsi_episode(
                        task_id=task_id,
                        item=item,
                        artifacts=artifacts,
                        primary_metric=primary_metric,
                        surfaces=_surfaces_for(node_id),
                        wrapper=wrapper,
                        log_rules=loaded_rules,
                        reference_answer=ref_ans,
                        conditions=item_conditions,
                    )
                    digest_text = await swarm.digest_one(node_id, task_id, cleaned, passed_episode=passed_episode)
                    summary_text = (await db.get_summary(node_id, task_id, passed_episode)) or digest_text
                    succeeded.append({"node_id": node_id, "task_id": task_id, "passed_episode": passed_episode})
                    digest_rows.append(
                        {
                            "node_id": node_id,
                            "task_id": task_id,
                            "passed_episode": passed_episode,
                            "digest": digest_text,
                            "digest_summary": summary_text,
                        }
                    )
                    if not passed_episode and task_id in allowed_rollout_tasks:
                        snippet = " ".join(summary_text.split())[:240]
                        findings.append(
                            DiagnosticFinding(
                                observation=f"{node_id}/{task_id}: {snippet}",
                                hypothesis=f"Episode failure on {task_id} indicates a harness gap to address.",
                                task_ids=(task_id,),
                                paths=(),
                                components=(),
                                insufficient_evidence="",
                            )
                        )
                except BudgetExhausted:
                    raise
                except Exception as exc:
                    safe_err = error_message(exc)
                    logger.warning(
                        "[WallaceDigester] episode failed node=%s task=%s episode=%s (%s: %s); will re-queue",
                        node_id,
                        task_id,
                        passed_episode or "failed",
                        type(exc).__name__,
                        safe_err,
                    )
                    failed.append(
                        {
                            "node_id": node_id,
                            "task_id": task_id,
                            "passed_episode": passed_episode,
                            "error": f"{type(exc).__name__}: {safe_err}",
                        }
                    )

            try:
                async with asyncio.TaskGroup() as group:
                    for entry in batch:
                        group.create_task(_digest_entry(entry))
            except BaseExceptionGroup as group:
                budget_exc = _find_budget_exhausted(group)
                if budget_exc is not None:
                    raise budget_exc from group
                raise

            payload = {"succeeded": succeeded, "failed": failed}
            self._record(ctx, payload, digest_rows)
            return DiagnosisReport(
                parent_snapshot_id=parent_id or "wallace",
                summary=f"digested {len(succeeded)}/{len(batch)} episodes",
                findings=tuple(findings),
                plan=json.dumps(payload, ensure_ascii=False),
            )
        finally:
            db.close()

    @staticmethod
    def _record(ctx, payload: Mapping[str, Any], digest_rows: Sequence[Mapping[str, Any]]) -> None:
        recorder = getattr(ctx, "record", None)
        if recorder is not None:
            recorder("wallace-digest-batch", dict(payload))
            recorder("wallace-digests", {"digests": list(digest_rows)})
