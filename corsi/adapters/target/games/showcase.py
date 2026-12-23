# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generate a bounded spectator artifact for Game-based targets."""

import argparse
import importlib
import json
import secrets
import sys
import uuid
from pathlib import Path

from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from corsi.substrate.telemetry.runtime_logging import progress_logger


def selected_snapshot(directory):
    selected = None
    for line in (directory / "archive.jsonl").read_text(encoding="utf-8").splitlines():
        event = json.loads(line)["event"]
        if event["kind"] == "attempt_finished" and event.get("status") == "updated":
            selected = event.get("candidate", {}).get("snapshot_id") or selected
        if event.get("metadata", {}).get("key") == "run:finished":
            value = json.loads((directory / event["artifacts"][0]["path"]).read_bytes())
            selected = value.get("selected_version") or selected
    if not selected:
        raise ValueError("No selected version has been published yet")
    return selected


def create(directory, snapshot=None, *, excluded_seeds=(), rules=None, reuse=False):
    """Publish one new random-seed replay; failures leave no complete artifact."""
    directory = Path(directory).resolve()
    config = {}
    for line in (directory / "archive.jsonl").read_text(encoding="utf-8").splitlines():
        event = json.loads(line)["event"]
        if event.get("metadata", {}).get("key") == "recipe:identity":
            identity = json.loads((directory / event["artifacts"][0]["path"]).read_bytes())
            config = identity["config"]
            break
    if rules is None:
        rules = config.get("target", {}).get("adapter", {}).get("config", {})
    snapshot = snapshot or selected_snapshot(directory)
    store = SnapshotStore(directory, FileRules(lambda _: True, "spectator-showcase"), create=False)
    frozen = store.load(snapshot)
    if reuse:
        for path in sorted(
            (directory / "game-rollouts" / snapshot).glob("*/manifest.json"),
            key=lambda p: p.stat().st_mtime_ns,
            reverse=True,
        ):
            value = json.loads(path.read_bytes())
            if value.get("complete") is True and value.get("purpose") == "showcase":
                return dict(snapshot_id=snapshot, seed=value["seed"], manifest=str(path), purpose="showcase")
    excluded = {17, 101, 211, 307, 1009, *excluded_seeds}
    for seeds in config.get("evaluation", {}).get("benchmark", {}).get("config", {}).get("seed_sets", {}).values():
        excluded.update(seeds)
    for manifest in (directory / "game-rollouts").glob("*/*/manifest.json"):
        try:
            excluded.add(json.loads(manifest.read_bytes()).get("seed"))
        except (OSError, ValueError):
            continue
    seed = secrets.randbelow(2**31 - 1) + 1
    while seed in excluded:
        seed = secrets.randbelow(2**31 - 1) + 1
    evidence = directory / "showcase-evidence" / uuid.uuid4().hex
    with store.materialize(frozen) as workspace:
        descriptor = json.loads((workspace / "context/game.json").read_bytes())
        module, name = descriptor["implementation"].split(":")
        game = getattr(importlib.import_module(module), name)()
        if game.requires_managed_model_calls(rules or {}):
            raise ValueError("Model-driven showcases must use managed orchestrator showcase calls")
        result = game.run(
            workspace, evidence, dict(seed=seed, rules=rules or {}, evaluation_purpose="showcase"), rules or {}
        )
        if result.get("complete") is not True or result.get("invalid"):
            raise ValueError("Incomplete showcase")
        manifest = directory / game.publish(
            result, evidence, directory, snapshot, "independent-showcase", workspace=workspace, purpose="showcase"
        )
    value = json.loads(manifest.read_bytes())
    return dict(snapshot_id=snapshot, seed=value["seed"], manifest=str(manifest), purpose="showcase")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--snapshot")
    args = parser.parse_args()
    progress_logger(__name__, sys.stdout).info("%s", json.dumps(create(args.run_dir, args.snapshot)))


if __name__ == "__main__":
    main()
