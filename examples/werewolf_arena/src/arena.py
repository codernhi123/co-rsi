# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Standalone preview, scheduling and paired reports for the Werewolf case."""
import asyncio
import math
import random
from pathlib import Path

from corsi.adapters.benchmark.games.werewolf.context.game import arena
from corsi.adapters.benchmark.games.werewolf.context.game.arena import gather_owned

from corsi.adapters.benchmark.games.werewolf.context.game.game import LANES, ROLES
from .seed import baseline
from corsi.adapters.benchmark.games.werewolf.context.game.harness import digest, publish, runtime_fingerprint


def schedule(seed, games=None):
    games = len(LANES) if games is None else games
    if type(games) is not int or games < len(LANES) or games % len(LANES):
        raise ValueError('Formal games must be a positive multiple of the task seat count')
    rng = random.Random(seed)
    result = []
    for _ in range(games // len(LANES)):
        roles = list(ROLES)
        rng.shuffle(roles)
        game_seed = rng.randrange(1, 2 ** 32)
        for shift in range(len(LANES)):
            # Each lane occupies every seat and every role exactly once per group.
            order = [LANES[(seat - shift) % len(LANES)] for seat in range(len(LANES))]
            result.append(dict(index=len(result), seed=game_seed, roles=roles, lineup=order))
    return result


async def play(plan, products=None, **options):
    supplied = products or {}
    roster = {lane['id']: supplied.get(lane['id']) or baseline(lane)
              for lane in plan.get('lineup') or LANES}
    return await arena.play(plan, roster, **options)


def score(records, lane, *, expected=None):
    counts = {'wolf': 0, 'village': 0}
    wins = dict(counts)
    faults = 0
    outcomes = []
    for record in records:
        seat = next(i for i, p in enumerate(record['lineup']) if p['id'] == lane)
        team = 'wolf' if record['roles'][seat] == 'wolf' else 'village'
        won = int(record['winner'] == team)
        counts[team] += 1
        wins[team] += won
        outcomes.append(won)
        faults += sum(e['kind'] == 'fault' and e.get('seat') == seat for e in record['events'])
    rates = {team: wins[team] / counts[team] if counts[team] else None for team in counts}
    balanced = sum(rates.values()) / 2 if all(v is not None for v in rates.values()) else None
    return dict(games=len(records), planned=expected if expected is not None else len(records),
                complete=expected is None or expected == len(records), counts=counts, wins=wins,
                rates=rates, balanced_win_rate=balanced, total_wins=sum(wins.values()),
                faults=faults, outcomes=outcomes)


def paired(parent, candidate):
    if (
        not parent["complete"]
        or not candidate["complete"]
        or parent["counts"] != candidate["counts"]
    ):
        return {'promoted': False, 'reason': 'incomplete_evaluation'}
    if parent['balanced_win_rate'] is None or candidate['balanced_win_rate'] is None:
        return {'promoted': False, 'reason': 'missing_role_coverage'}
    gains = []
    # Balanced schedule contains 1/4 wolves, 3/4 good players. Reweight paired differences.
    # Team labels are supplied in evaluation order, never inferred from outcomes.
    for team, before, after in zip(
        parent["teams"], parent["outcomes"], candidate["outcomes"], strict=False
    ):
        gains.append((after - before) * len(parent['outcomes']) / (2 * parent['counts'][team]))
    delta = candidate['balanced_win_rate'] - parent['balanced_win_rate']
    n = len(gains)
    se = math.sqrt(sum((g - delta) ** 2 for g in gains) / (n * (n - 1))) if n > 1 else None
    return dict(
        promoted=delta > 0,
        delta=delta,
        paired_wins=sum(
            a > b for a, b in zip(candidate["outcomes"], parent["outcomes"], strict=False)
        ),
        paired_losses=sum(
            a < b for a, b in zip(candidate["outcomes"], parent["outcomes"], strict=False)
        ),
        approximate_95_interval=[max(-1, delta - 1.96 * se), min(1, delta + 1.96 * se)]
        if se is not None
        else None,
        interval_note="配对正态近似；小样本及相关座位轮换不能证明统计显著性",
        reason="higher_balanced_win_rate" if delta > 0 else "retain_parent",
    )


async def evaluate(
    plans,
    products,
    output,
    *,
    mode="preview",
    decision_seconds=120,
    game_seconds=3600,
    on_progress=None,
    stop=None,
    on_game=None,
    workers=1,
):
    if type(workers) is not int or not 1 <= workers <= 8:
        raise ValueError('Match workers must be 1..8')
    output = Path(output)
    completed = {}
    slots = asyncio.Semaphore(workers)
    fingerprint = runtime_fingerprint()
    publish(
        output / "plan.json",
        {
            "plans": plans,
            "products": {k: digest(v) for k, v in products.items()},
            "mode": mode,
            "decision_seconds": decision_seconds,
            "game_seconds": game_seconds,
            "runtime": fingerprint,
            "workers": workers,
        },
    )
    async def match(position, plan):
        async with slots:
            if runtime_fingerprint() != fingerprint:
                raise RuntimeError('Scenario changed during evaluation; start a new run')
            if stop and stop():
                return
            record = await play(
                plan,
                products,
                mode=mode,
                decision_seconds=decision_seconds,
                game_seconds=game_seconds,
                work=output / f"game-{plan['index']:04d}",
                stop=stop,
                on_update=on_game,
            )
            completed[position] = record
            ordered = [completed[k] for k in sorted(completed)]
            report = {
                "complete": len(ordered) == len(plans),
                "completed": len(ordered),
                "planned": len(plans),
                "mode": mode,
                "runtime": fingerprint,
                "workers": workers,
                "scores": {
                    lane["id"]: score(ordered, lane["id"], expected=len(plans)) for lane in LANES
                },
            }
            publish(output / 'report.json', report)
            if on_progress:
                on_progress(report)
    await gather_owned(match(position, plan) for position, plan in enumerate(plans))
    # Pairing depends on the frozen plan, never on nondeterministic finish order.
    records = [completed[k] for k in sorted(completed)]
    scores = {lane['id']: score(records, lane['id'], expected=len(plans)) for lane in LANES}
    for lane, value in scores.items():
        value["teams"] = [
            "wolf"
            if r["roles"][next(i for i, p in enumerate(r["lineup"]) if p["id"] == lane)] == "wolf"
            else "village"
            for r in records
        ]
    return records, scores
