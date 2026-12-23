# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Local scenario entry: serve, probe, evaluate or native harness evolution."""
import argparse
import asyncio
import json
from pathlib import Path
import secrets
import sys
import time
import os
from .src.arena import evaluate, play, schedule, score
from corsi.adapters.benchmark.games.werewolf.context.game.game import LANES
from .src.seed import baseline
from corsi.adapters.benchmark.games.werewolf.context.game.harness import digest, dumps, publish, validate


async def probe(workspace, games=1, agent_id=None):
    from corsi.substrate.process.supervision import ProcessRun
    if games != 1 or not agent_id:
        raise ValueError('Managed task probe requires --agent-id and one local game')
    workspace = workspace.resolve(strict=True)
    run = ProcessRun()
    raw, _ = await run.execute([sys.executable, str(workspace / 'context/tools/probe.py')], b'',
        cwd=workspace, env=dict(os.environ, CORSI_ACTIVE_AGENT=agent_id, PYTHONDONTWRITEBYTECODE='1'),
        timeout=3600, output_limit=2 * 1024 * 1024, fail_on_output_limit=True)
    if run.process.returncode or run.cleanup_error:
        raise RuntimeError('Local task probe failed or cleanup unconfirmed')
    return json.loads(raw)


def main():
    # Explicit opt-in only. Credentials are injected into server memory, never API state.
    if os.environ.get('CORSI_MODEL_ENV'):
        from dotenv import dotenv_values
        if not Path(os.environ['CORSI_MODEL_ENV']).is_file():
            raise ValueError('CORSI_MODEL_ENV must point to an existing model configuration file')
        values = dotenv_values(os.environ['CORSI_MODEL_ENV'])
        for key in ('OPENAI_API_KEY', 'OPENAI_BASE_URL', 'MODEL_NAME'):
            if values.get(key):
                os.environ[key] = values[key]
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    serve = sub.add_parser('serve')
    serve.add_argument('--port', type=int, default=8768)
    serve.add_argument('--host', default='127.0.0.1')
    serve.add_argument('--output', type=Path, required=True)
    local = sub.add_parser('probe')
    local.add_argument('--workspace', type=Path, required=True)
    local.add_argument('--games', type=int, default=1)
    local.add_argument('--agent-id', required=True)
    for name in ('evaluate', 'evolve'):
        p = sub.add_parser(name)
        p.add_argument('--output', type=Path, required=True)
        p.add_argument('--games', type=int, default=6)
        p.add_argument('--decision-seconds', type=int, default=120)
        p.add_argument('--game-seconds', type=int, default=3600)
        p.add_argument('--rollout-workers', '--match-workers', dest='match_workers', type=int, default=1)
        if name == 'evaluate':
            p.add_argument('--mode', choices=['preview', 'native'], default='preview')
            p.add_argument('--seed', type=int, default=20261123)
        else:
            p.add_argument('--rounds', type=int, default=5)
            p.add_argument('--optimize-seconds', type=int, default=1800)
            p.add_argument('--optimizer-workers', type=int, default=1)
            p.add_argument('--warmup-from', type=Path)
    args = parser.parse_args()
    if args.command == 'serve':
        from .src.server import serve
        serve(args.host, args.port, args.output)
        return
    if args.command == 'probe':
        result = asyncio.run(probe(args.workspace, args.games, args.agent_id))
    elif args.command == 'evaluate':
        if min(args.decision_seconds, args.game_seconds) <= 0:
            parser.error('Time limits must be positive')
        args.output.mkdir(parents=True, exist_ok=False)
        _, result = asyncio.run(evaluate(schedule(args.seed, args.games), {p['id']: baseline(p) for p in LANES},
            args.output, mode=args.mode, decision_seconds=args.decision_seconds, game_seconds=args.game_seconds,
            workers=args.match_workers))
    else:
        from .src.optimize import evolve
        result = asyncio.run(evolve(args.output, rounds=args.rounds, optimize_seconds=args.optimize_seconds,
            evaluation_games=args.games, decision_seconds=args.decision_seconds, game_seconds=args.game_seconds,
            match_workers=args.match_workers, optimizer_workers=args.optimizer_workers, warmup_from=args.warmup_from))
    sys.stdout.write(dumps(result) + "\n")
    sys.stdout.flush()


if __name__ == '__main__':
    main()

