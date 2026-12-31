# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional local feedback; never calls platform formal evaluation or Gate."""

import asyncio
import json
import os
import secrets
import sys
import tempfile
from importlib.machinery import PathFinder
from importlib.util import module_from_spec
from pathlib import Path

if __package__:
    from ..game.game import LANES
    from .match import match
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
    from context.game.game import LANES
    from context.tools.match import match


def main(result_stream):
    runtime = json.loads(Path("context/runtime.json").read_text(encoding="utf-8"))
    order = [lane["id"] for lane in LANES]
    backend_override = os.environ.get("CORSI_WEREWOLF_BACKEND_OVERRIDE") or None
    if backend_override not in (None, "liteagent"):
        raise ValueError("Invalid CORSI_WEREWOLF_BACKEND_OVERRIDE")
    with tempfile.TemporaryDirectory(prefix="werewolf-local-probe-") as output:
        value = asyncio.run(
            match(
                dict(
                    group=dict(order=order, seed=secrets.randbits(32)),
                    cohort=0,
                    mode="native",
                    backend_override=backend_override,
                    decision_seconds=runtime["decision_seconds"],
                    game_seconds=runtime["game_seconds"],
                    development=True,
                    development_max_decisions=16,
                    output=output,
                )
            )
        )
        value.update(kind="local_training_only", agent=os.environ["CORSI_ACTIVE_AGENT"])
        replay = json.loads(Path(value["replay"]).read_text(encoding="utf-8"))
        value["training_record"] = {key: replay[key] for key in ("seed", "lineup", "winner", "reason")}
        seat = order.index(os.environ["CORSI_ACTIVE_AGENT"])
        value["training_record"]["own_role"] = replay["roles"][seat]
        value["training_record"]["events"] = [
            {key: item for key, item in event.items() if key != "evidence"}
            for event in replay["events"]
            if event.get("visibility") in ("public", seat)
        ]
        value["development_score"] = value["development_metrics"][
            os.environ["CORSI_ACTIVE_AGENT"] + ".development_score"
        ]
        value.pop("metrics", None)
        value.pop("development_metrics", None)
        value.pop("replay", None)  # Never hand a native session tree to the optimizer.
    result_stream.write(json.dumps(value) + "\n")
    result_stream.flush()


if __name__ == "__main__":
    main(sys.stdout)
