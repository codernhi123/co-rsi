"""One private practice client for every local game; never materializes opponents."""

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path

from corsi.substrate.telemetry.runtime_logging import progress_logger


def practice(source, seed, seat=0, max_ticks=300, *, timeout=180):
    mailbox = Path(os.environ.get("CORSI_GAME_PROBE_MAILBOX") or os.environ["CORSI_TANK_PROBE_MAILBOX"])
    identity = uuid.uuid4().hex
    request, response = mailbox / (identity + ".request.json"), mailbox / (identity + ".response.json")
    temporary = request.with_suffix(".tmp")
    temporary.write_text(json.dumps(dict(source=source, seed=seed, seat=seat, max_ticks=max_ticks)))
    temporary.replace(request)
    deadline = time.monotonic() + timeout
    while not response.exists():
        if time.monotonic() > deadline:
            raise TimeoutError("Private game practice response timed out")
        time.sleep(0.1)
    value = json.loads(response.read_bytes())
    # Remove the request first: a supervisor poll cannot execute it again after
    # the response disappears. The compressed supervisor history is durable.
    request.unlink(missing_ok=True)
    response.unlink(missing_ok=True)
    if not value.get("complete"):
        raise RuntimeError(value.get("error", "Incomplete game practice"))
    return value


def main(root=None):
    parser = argparse.ArgumentParser(description="Inspect the game interface or test your policy.")
    parser.add_argument("--describe", action="store_true")
    parser.add_argument("--policy", type=Path)
    parser.add_argument("--role", help="Player ID when testing an export outside its declared directory")
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--seat", type=int, default=0)
    parser.add_argument("--max-ticks", type=int)
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--stdout-only",
        action="store_true",
        help="Print practice summary JSON without creating output files.",
    )
    args = parser.parse_args()
    root = Path(root or Path.cwd())
    descriptor = json.loads((root / "context/game.json").read_bytes())
    if args.describe:
        progress_logger(__name__, sys.stdout).info("%s", json.dumps(descriptor, ensure_ascii=False))
        return
    if not args.stdout_only and not args.output:
        parser.error("--output is required for a test")
    policies = list(
        dict.fromkeys(root / item["policy"] for item in descriptor["players"] if (root / item["policy"]).is_file())
    )
    active_role = args.role or os.environ.get("CORSI_ACTIVE_AGENT") or None
    declared = next((root / p["policy"] for p in descriptor["players"] if p["id"] == active_role), None)
    policy = args.policy or declared or (policies[0] if len(policies) == 1 else None)
    if policy is None:
        parser.error("--policy is required when several players are visible")
    source = policy.read_text(encoding="utf-8")
    ticks = args.max_ticks or descriptor["practice"]["default_ticks"]
    if os.environ.get("CORSI_GAME_PROBE_MAILBOX") or os.environ.get("CORSI_TANK_PROBE_MAILBOX"):
        value = practice(
            source, args.seed, args.seat, ticks, timeout=descriptor["practice"].get("timeout_seconds", 180)
        )
    else:
        import importlib
        import tempfile

        module, name = descriptor["implementation"].rsplit(":", 1)
        game = getattr(importlib.import_module(module), name)()
        role = active_role or next(
            (
                p["id"]
                for p in descriptor["players"]
                if policy.resolve().is_relative_to((root / p["policy"]).parent.resolve())
            ),
            None,
        )
        if role not in {p["id"] for p in descriptor["players"]}:
            parser.error("choose a declared --role for this exported policy")
        if role is None or not 0 <= args.seat < len(descriptor["players"]):
            parser.error("policy must belong to a declared player; seat must be valid")
        order = [p["id"] for p in descriptor["players"] if p["id"] != role]
        order.insert(args.seat, role)
        with tempfile.TemporaryDirectory(prefix="game-practice-") as temporary:
            value = game.practice(root, Path(temporary), source, role, args.seed, order, ticks)
    summary = {k: v for k, v in value.items() if k != "decisions"}
    if not args.stdout_only:
        args.output.mkdir(parents=True, exist_ok=False)
        (args.output / "practice.json").write_text(json.dumps(value), encoding="utf-8")
    progress_logger(__name__, sys.stdout).info("%s", json.dumps(summary))
