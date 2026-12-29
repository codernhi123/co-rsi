# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DiagnoseOperator owning Wallace RSI's proposer.db writes and concurrent episode digestion."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from corsi.algorithm.wallace.digester.cleaner import Wrapper, load_log_rules
from corsi.algorithm.wallace.digester.database import TaskDatabase
from corsi.algorithm.wallace.digester.digesters import DigesterSwarm
from corsi.algorithm.wallace.digester.trace_adapter import clean_corsi_episode
from corsi.algorithm.wallace.proposer.model_bridge import BoundChatModel, BoundOpenJiuwenModel, call_chat_model
from corsi.algorithm.wallace.surfaces import LAYOUTS, SurfaceError, read_surfaces
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport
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
    """Sole writer of ``proposer.db``; digests orchestrator-dispatched batches of Train episodes."""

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

    def diagnose(self, candidate, rollout, ctx) -> DiagnosisReport:
        parent_id = str(
            getattr(candidate, "snapshot_id", None)
            or (rollout.get("snapshot_id") if isinstance(rollout, Mapping) else None)
            or (getattr(ctx, "inputs", None) or {}).get("wallace_parent_snapshot_id")
            or ""
        )
        return asyncio.run(self._run_async(ctx, parent_id))

    async def _run_async(self, ctx, parent_id: str) -> DiagnosisReport:
        inputs = dict(getattr(ctx, "inputs", None) or {})
        cfg = getattr(ctx, "config", None) or {}
        state_dir = getattr(ctx, "component_state_dir", None) or cfg.get("component_state_dir")
        explicit_db = inputs.get("wallace_db_dir")
        if explicit_db:
            db_dir = Path(str(explicit_db))
        elif state_dir is not None:
            db_dir = Path(state_dir) / "wallace_db"
        else:
            raise RuntimeError("WallaceDigester requires ctx.component_state_dir (or wallace_db_dir) for proposer.db")

        db = TaskDatabase(db_dir, read_only=False)
        try:
            loaded_rules = load_log_rules(self.log_rules)
            sync_payload = inputs.get("wallace_db_sync")
            if isinstance(sync_payload, Mapping):
                await db.sync_from_payload(sync_payload)

            node_files_map: Mapping[str, Any] = inputs.get("wallace_node_files") or {}
            batch_file_raw = inputs.get("wallace_batch_file")
            if batch_file_raw:
                batch_file = Path(str(batch_file_raw))
                if batch_file.is_file():
                    loaded_payload = json.loads(batch_file.read_text(encoding="utf-8"))
                    batch = list(loaded_payload.get("batch") or ())
                    node_files_map = {
                        str(nid): {
                            str(path): base64.b64decode(val.encode("ascii")) if isinstance(val, str) else bytes(val)
                            for path, val in (files or {}).items()
                        }
                        for nid, files in (loaded_payload.get("node_files") or {}).items()
                    }
                else:
                    logger.warning("[WallaceDigester] missing batch file %s; falling back to inline input", batch_file)
                    batch = list(inputs.get("wallace_digest_batch") or ())
            else:
                batch = list(inputs.get("wallace_digest_batch") or ())
            if not batch:
                payload = {
                    "db_path": str(db.db_file),
                    "db_dir": str(db.path),
                    "succeeded": [],
                    "failed": [],
                }
                self._record(ctx, payload)
                return DiagnosisReport(
                    parent_snapshot_id=parent_id or "wallace",
                    summary="wallace_digester synced tree state",
                    findings=(),
                    plan=json.dumps(payload, ensure_ascii=False),
                )

            named_models = getattr(ctx, "models", None) or {}
            bound_model = (named_models.get("digester") if isinstance(named_models, Mapping) else None) or getattr(
                ctx, "model", None
            )
            if bound_model is None:
                raise RuntimeError("WallaceDigester requires a metered ctx.model to digest episodes")
            llm_model = BoundOpenJiuwenModel(bound_model)
            chat_client = BoundChatModel(llm_model)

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
            log_dir = db_dir / "digester_logs"
            swarm = DigesterSwarm(
                chat=_chat,
                db_conn=db,
                log_dir=log_dir,
                wrapper=wrapper,
                log_rules=loaded_rules,
                max_calls=max(1, min(self.digester_concurrency, len(batch))),
                summary_chars=self.digester_summary_chars,
            )

            surfaces_cache: dict[str, Any] = {}
            primary_metric = str(inputs.get("wallace_primary_metric") or "")

            def _surfaces_for(node_id: str):
                if node_id in surfaces_cache:
                    return surfaces_cache.get(node_id)
                raw_files = node_files_map.get(node_id)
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

            async def _digest_entry(entry: Mapping[str, Any]) -> None:
                node_id = str(entry.get("node_id") or "")
                task_id = str(entry.get("task_id") or "")
                passed_episode = str(entry.get("passed_episode") or "")
                item = entry.get("item") if isinstance(entry.get("item"), Mapping) else {}
                artifacts = entry.get("artifacts") if isinstance(entry.get("artifacts"), Mapping) else {}
                ref_ans = str(entry.get("reference_answer") or "")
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
                    )
                    await swarm.digest_one(node_id, task_id, cleaned, passed_episode=passed_episode)
                    succeeded.append({"node_id": node_id, "task_id": task_id, "passed_episode": passed_episode})
                except BudgetExhausted:
                    raise
                except Exception as exc:
                    logger.warning(
                        "[WallaceDigester] episode failed node=%s task=%s episode=%s (%s: %s); will re-queue",
                        node_id,
                        task_id,
                        passed_episode or "failed",
                        type(exc).__name__,
                        exc,
                    )
                    failed.append(
                        {
                            "node_id": node_id,
                            "task_id": task_id,
                            "passed_episode": passed_episode,
                            "error": f"{type(exc).__name__}: {exc}",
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

            payload = {
                "db_path": str(db.db_file),
                "db_dir": str(db.path),
                "succeeded": succeeded,
                "failed": failed,
            }
            self._record(ctx, payload)
            return DiagnosisReport(
                parent_snapshot_id=parent_id or "wallace",
                summary=f"digested {len(succeeded)}/{len(batch)} episodes",
                findings=(),
                plan=json.dumps(payload, ensure_ascii=False),
            )
        finally:
            db.close()

    @staticmethod
    def _record(ctx, payload: Mapping[str, Any]) -> None:
        recorder = getattr(ctx, "record", None)
        if recorder is not None:
            recorder("wallace-digest-batch", dict(payload))
