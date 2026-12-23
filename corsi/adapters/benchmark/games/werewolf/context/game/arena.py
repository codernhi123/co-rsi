# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Task-owned matches, seat/role schedules and paired win-rate evaluation."""

import asyncio
import time
from pathlib import Path

from .game import Game
from .harness import digest, publish
from .players import Player


async def play(
    plan,
    products,
    *,
    mode="preview",
    decision_seconds=120,
    game_seconds=3600,
    max_days=10,
    work=None,
    on_update=None,
    pace=0,
    gate=None,
    stop=None,
    decision_limit=None,
    evaluation_kind="formal",
    save_replay=True,
):
    work = Path(work or ".")
    game = Game(
        plan["seed"],
        roles=plan.get("roles"),
        lineup=plan.get("lineup"),
        game_id=str(plan.get("id", f"game-{plan.get('index', 0)}-{plan['seed']}")),
        max_days=max_days,
    )
    players = [
        Player(lane, products[lane["id"]], mode=mode, work=work / f"seat-{s}") for s, lane in enumerate(game.lineup)
    ]
    deadline = time.monotonic() + game_seconds
    if on_update:
        on_update(game)
    try:
        while game.winner is None:
            if stop and stop():
                game.end("draw", "cancelled")
                break
            if gate:
                while not gate.is_set():
                    if stop and stop():
                        break
                    await asyncio.sleep(0.1)
                    # Pausing the preview does not consume the game budget.
                    deadline += 0.1
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                game.end("draw", "game_timeout")
                break
            # Secret ballots are independent and observe the same committed state.
            # Speech remains sequential so later speakers hear earlier statements.
            seats = list(game.queue) if game.phase in {"vote", "night_wolf"} else [game.actor]
            if decision_limit is not None and sum(player.calls for player in players) + len(seats) > decision_limit:
                game.end("draw", "development_limit")
                break
            observations = [dict(game.observation(seat), action_required=True) for seat in seats]
            answers = await gather_owned(
                players[seat].decide(obs, min(decision_seconds, remaining))
                for seat, obs in zip(seats, observations, strict=False)
            )
            if time.monotonic() >= deadline:
                game.end("draw", "game_timeout")
                break
            for seat, (action, evidence, fault) in zip(seats, answers, strict=False):
                game.submit(seat, action, fault=fault, evidence=evidence)
            if on_update:
                on_update(game)
            delay = pace() if callable(pace) else pace
            if delay:
                await asyncio.sleep(delay)
    finally:
        await gather_owned(player.close() for player in players)
    record = game.record()
    record["mode"] = mode
    record["player_calls"] = sum(player.calls for player in players)
    record["products"] = {p.lane["id"]: digest(p.product) for p in players}
    record["decision_seconds"], record["game_seconds"] = decision_seconds, game_seconds
    record["evaluation_kind"] = evaluation_kind
    record["decision_limit"] = decision_limit
    record["max_days"] = max_days
    if save_replay:
        publish(work / "replay.json", record)
    if on_update:
        on_update(game)
    return record


async def gather_owned(coroutines):
    """An execution failure waits for every sibling's cancellation and cleanup."""
    tasks = [asyncio.create_task(coroutine) for coroutine in coroutines]
    try:
        return await asyncio.gather(*tasks)
    except BaseException as original:
        for task in tasks:
            if not task.done():
                task.cancel()
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        from corsi.kernel.evaluation.evaluator import ExecutionUncertain

        for outcome in outcomes:
            if isinstance(outcome, ExecutionUncertain) and outcome is not original:
                raise outcome from original
        raise
