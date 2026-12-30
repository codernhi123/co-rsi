# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Replay frozen WorkBuddy submissions without running a Target."""

import argparse
import asyncio
import json
import re
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from corsi.adapters.benchmark.binding import dataset_provider, experiment_binding, resolve_type
from corsi.adapters.benchmark.judge.checks import strict_json
from corsi.adapters.benchmark.judge.client import token_usage
from corsi.adapters.benchmark.judge.quality import diagnose
from corsi.adapters.benchmark.pinned_data import digest
from corsi.adapters.benchmark.workbuddy_office import dataset, verifier, worker, workspace
from corsi.substrate.sandbox.backends.protocol import SandboxSpec
from corsi.substrate.sandbox.payload import pack_relative_tar
from corsi.substrate.storage._archive_storage import read_regular

# Frozen development samples contain only one workbook, never a full workspace.
OUTPUTS = {
    "drug-inventory-split-L2-006": "output/result.xlsx",
    "procurement-reconcile-L3-015": "output/对账报告.xlsx",
    "health-quote-L2-003": "output/报价表.xlsx",
    "ticket-weekly-L3-010": "output/result.xlsx",
    "stock-fund-return-compare-L3-010": "output/stock_fund_return_compare.xlsx",
    "fund-product-table-normalize-L3-017": "output/fund_product_normalized.xlsx",
    "channel-period-compare-L4-017": "output/result.xlsx",
    "subscription-credit-reconcile-L4-024": "output/subscription_credit_reconciliation.xlsx",
    "indicator-window-rules-L4-005": "output/indicator_window_rules.xlsx",
    "trade-pnl-positions-L4-007": "output/trade_pnl_review.xlsx",
}


def _observation(row, selected):
    if not isinstance(row, dict) or row.get("task_id") not in selected:
        raise ValueError("Unselected Office task")
    item = dict(task_id=row["task_id"], candidate_id=row.get("candidate_id"))
    if row.get("missing") is True and set(row) == {*item, "missing"}:
        return dict(item, status="missing")
    sha = row.get("sha256")
    if set(row) != {*item, "sha256", "reward"} or not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{64}", sha):
        raise ValueError("Expected missing=true or a submission digest and reward")
    return dict(item, status="graded", reference=0, reward=row["reward"])


def replay(reference, rows, *, base_dir, directory):
    """Validate the full batch before building images or making judge calls."""
    if reference.get("use") != "workbuddy_office":
        raise ValueError("Select workbuddy_office")
    binding = experiment_binding(reference)
    cls = resolve_type(binding)
    provider = dataset_provider(reference)
    config = reference["config"].copy()
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        context = dict(root=root, base_dir=base_dir, cache=root / "cache", offline=True, cancelled=lambda: False)
        plan = provider.plan_dataset(config, context)
        if not plan or not plan["input_resources"] or not config.get("task_ids"):
            raise ValueError("Replay requires a local archive and eval50 task_ids")
        if not set(config["task_ids"]).issubset(OUTPUTS):
            raise ValueError("Replay supports only single-XLSX development tasks")
        rows = list(rows)
        if not rows:
            raise ValueError("Empty Office replay manifest")
        items = [_observation(row, config["task_ids"]) for row in rows]
        diagnose(items)
        for sha in {row["sha256"] for row in rows if "sha256" in row}:
            blob = read_regular(directory, sha)
            if digest(blob) != sha:
                raise ValueError("Changed Office submission")
            (root / sha).write_bytes(blob)
        provider.materialize_dataset(plan, context)
        settings = cls.resolve_config(binding["config"], base_dir=root)
        tasks = {key: task for _, key, task in dataset.verified_tasks(settings["manifest"])}
        asyncio.run(_grade(cls, settings, tasks, root, rows, items))
        return items


async def _grade(cls, settings, tasks, root, rows, items):
    judge = None if cls.no_model else worker.runtime(settings["judge_model"])
    backend = workspace.acquire(settings)
    await backend.preflight("runc")
    images = {}
    for row, item in zip(rows, items, strict=True):
        key = row["task_id"]
        if key not in images:
            images[key] = workspace.task_image(tasks[key], settings["image"])
        spec = SandboxSpec(
            run_id="office-replay", execution_id=uuid4().hex, role="verifier", isolation_level="runc",
            network_mode="no-network", working_dir="/workspace", image=images[key],
            env_whitelist={"PYTHONSAFEPATH": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        )
        async with workspace._owned(backend, await backend.create(spec)) as handle:
            if "sha256" in row:
                payload = pack_relative_tar({OUTPUTS[key]: (root / row["sha256"]).read_bytes()})
                await backend.copy_in(handle, payload, "/workspace")
            result = await verifier.verify(
                backend, handle, tasks[key], scoring=cls.scoring, judge_model=judge, timeout=settings["timeout"]
            )
        if result["evidence"]["missing"] != (item["status"] == "missing"):
            raise ValueError("Office delivery does not match the manifest")
        if item["status"] == "graded":
            item["reference"] = result["score"]
        scores = dict(score=result["score"], rules_score=result["rules_score"])
        item.update(scores=scores, token_usage=None)
        if judge:
            scores.update(composite_score=result["score"], judge_score=result["judge_score"])
            item["token_usage"] = token_usage(
                result["usage"], provider=cls.usage_provider, model=judge["config"]["model"]
            )


def write_jsonl(stream, observations):
    """Write a UTF-8 JSON object per line for the paired diagnostics CLI."""
    for item in observations:
        stream.write(json.dumps(item, allow_nan=False, ensure_ascii=False) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("directory", type=Path, help="Trusted local files named by lowercase SHA-256")
    args = parser.parse_args()
    reference = strict_json(args.config.read_text(encoding="utf-8"))
    rows = [strict_json(line) for line in args.manifest.read_text(encoding="utf-8").splitlines() if line.strip()]
    observations = replay(reference, rows, base_dir=args.config.parent, directory=args.directory)
    write_jsonl(sys.stdout, observations)


if __name__ == "__main__":
    main()
