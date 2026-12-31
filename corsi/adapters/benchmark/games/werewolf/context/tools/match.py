# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Task-owned match entry; imports game resources from the current snapshot."""

import asyncio
import json
import random
import sys
from importlib.machinery import PathFinder
from importlib.util import module_from_spec
from pathlib import Path

if __package__:
    from ..game.arena import play
    from ..game.game import LANES, ROLES
    from ..game.harness import load, validate
else:
    # Direct script entry must bind imports to this snapshot's context package.
    context_dir = Path(__file__).resolve().parents[1]
    context_package = sys.modules.get("context")
    if context_package is None:
        spec = PathFinder.find_spec("context", [str(context_dir.parent)])
        if spec is None or spec.submodule_search_locations is None:
            raise ImportError("Werewolf snapshot is missing its context package")
        context_package = module_from_spec(spec)
        sys.modules["context"] = context_package
        try:
            spec.loader.exec_module(context_package)
        except BaseException:
            del sys.modules["context"]
            raise
    elif str(context_dir) not in getattr(context_package, "__path__", ()):
        raise ImportError("Werewolf context belongs to another snapshot")
    from context.game.arena import play
    from context.game.game import LANES, ROLES
    from context.game.harness import load, validate


async def match(request):
    root = Path.cwd()
    group = request["group"]
    order = group["order"]
    lanes = {lane["id"]: lane for lane in LANES}
    if len(order) != len(lanes) or set(order) != set(lanes):
        raise ValueError("Task requires the declared harness agents")
    rng = random.Random(f"{group['seed']}:{request['cohort']}")
    roles = list(ROLES)
    rng.shuffle(roles)
    sources = {p["id"]: p["source"] for p in request.get("roster", [])}
    products = {
        name: (validate(json.loads(sources.get(name, ""))) if name in sources else load(root / "agents" / name))
        for name in order
    }
    backend_override = request.get("backend_override")
    if backend_override not in (None, "liteagent"):
        raise ValueError("backend_override must be null or 'liteagent'")
    lineup = [
        dict(lanes.get(name), backend=backend_override) if backend_override else lanes.get(name)
        for name in order
    ]
    plan = dict(seed=group["seed"], roles=roles, lineup=lineup, index=request["cohort"])
    record = await play(
        plan,
        products,
        mode=request["mode"],
        work=Path(request["output"]),
        decision_seconds=request["decision_seconds"],
        game_seconds=request["game_seconds"],
        max_days=(1 if request.get("development") else 10),
        decision_limit=(request.get("development_max_decisions", 16) if request.get("development") else None),
        evaluation_kind=("development" if request.get("development") else "formal"),
        save_replay=request.get("capture") != "result",
    )
    metrics = {}
    for seat, name in enumerate(order):
        wolf = roles[seat] == "wolf"
        won = record["winner"] == ("wolf" if wolf else "village")
        # Across all seat rotations each lane receives every task role.
        # Faction weights give equal weight to wolf and village win rates.
        metrics[name + ".balanced_win_rate"] = len(roles) / (2 * sum((role == "wolf") == wolf for role in roles)) * won
    development_metrics = {}
    if request.get("development"):
        dead = set()
        for event in record["events"]:
            if event["kind"] == "dawn":
                dead.update(event.get("deaths", []))
            if event["kind"] == "exile":
                dead.add(event["seat"])
        for seat, name in enumerate(order):
            own = {i for i, role in enumerate(roles) if (role == "wolf") == (roles[seat] == "wolf")}
            other = set(range(len(roles))) - own
            faction = "wolf" if roles[seat] == "wolf" else "village"
            score = (
                float(record["winner"] == faction)
                if record["winner"] in ("wolf", "village")
                else 0.5 + 0.5 * (len(dead & other) / len(other) - len(dead & own) / len(own))
            )
            development_metrics[name + ".development_score"] = score
    identity = {k: record[k] for k in ("seed", "products", "lineup", "player_calls", "evaluation_kind")}
    return dict(
        identity=identity,
        duration_ticks=len(record["events"]),
        metrics=metrics,
        development_metrics=development_metrics,
        evaluation_kind=record["evaluation_kind"],
        winner=record["winner"],
        reason=record["reason"],
        mode=record["mode"],
        replay=str(Path(request["output"]) / "replay.json"),
        faults=sum(event["kind"] == "fault" for event in record["events"]),
    )


def main(request_stream, result_stream):
    request = json.load(request_stream)
    result = asyncio.run(match(request))
    result_stream.write(json.dumps(result) + "\n")
    result_stream.flush()


if __name__ == "__main__":
    main(sys.stdin, sys.stdout)
