# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Assemble the task with reusable group operators; no independent evolution loop."""
import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path

import yaml

from corsi.adapters.benchmark.games.werewolf import benchmark as game_benchmark
from corsi.substrate.process.supervision import ProcessRun

from corsi.adapters.benchmark.games.werewolf.context.game.game import LANES

from .seed import SEED

CONTEXT = Path(game_benchmark.__file__).parent / 'context'


def project(directory):
    """Read only committed framework facts for the existing frontend."""
    from corsi.kernel.state.journal import Journal
    from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
    from corsi.substrate.storage.archive import Archive
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
    directory = Path(directory)
    path = directory / 'archive.jsonl'
    if not path.exists():
        return dict(rounds=[])
    with path.open(encoding='utf-8') as stream:
        first = json.loads(stream.readline())
    run_id = first['event']['run_id']
    store = SnapshotStore(directory, FileRules(lambda _: True, 'werewolf-projection'), create=False)
    archive = Archive(directory, run_id, snapshots={run_id: store}, read_only=True)
    journal, rounds = Journal(archive), []

    def scores(key, role):
        facts = EvaluationRecorder(archive).load(key)
        if not facts or facts[-1]['kind'] != 'report':
            return None
        value = facts[-1]['report']
        return dict(
            complete=value["complete"],
            balanced_win_rate=value["metrics"].get(role + ".balanced_win_rate"),
        )

    index = 0
    while archive.get(f'runtime:attempt-{index}-group:finished'):
        value = journal.get(f'attempt-{index}-group:finished')
        decisions = {}
        for role, row in value['decisions'].items():
            decisions[role] = dict(
                promoted=row["status"] == "promoted",
                delivery=dict(status=row["status"]),
                baseline=scores(
                    "baseline" if index == 0 else f"attempt-{index}-group:baseline", role
                ),
                score=scores(f"attempt-{index}-agent-{role}:group-val", role),
            )
        rounds.append(dict(round=index + 1, decisions=decisions))
        index += 1
    result = dict(rounds=rounds)
    if archive.get('runtime:run:finished'):
        result['framework_result'] = journal.get('run:finished')
    return result


def recipe(
    source,
    *,
    rounds=10,
    games=6,
    optimize_seconds=1800,
    decision_seconds=120,
    game_seconds=3600,
    optimizer_workers=2,
    rollout_workers=1,
    mode="native",
    role_agents=None,
):
    if games < len(LANES) or games % len(LANES) or rounds < 1:
        raise ValueError(
            "Positive rounds and a multiple of the task seat count formal games required"
        )
    agents = {}
    resource_directory = str(Path(source).resolve().parent / 'rollout-resources')
    for lane in LANES:
        name = lane['id']
        agents[name] = dict(
            backend="command",
            command=sys.executable,
            args=[
                "-m",
                "corsi.adapters.worker.native_edit",
                "--backend",
                lane["backend"],
                "--workspace",
                "{workspace}",
                "--prompt-file",
                "{prompt_file}",
                "--state-dir",
                "{state_dir}",
                "--agent-id",
                name,
                "--editable",
                f"agents/{name}/harness.json",
                "--seconds",
                str(optimize_seconds),
                "--tools-file",
                "context/worker.json",
                "--resource-directory",
                resource_directory,
                "--resource-slots",
                str(rollout_workers),
            ],
            env=[
                "PYTHONPATH",
                "PYTHONDONTWRITEBYTECODE",
                "OPENAI_API_KEY",
                "OPENAI_BASE_URL",
                "MODEL_NAME",
                "CORSI_JIUWEN_BACKEND",
            ],
        )

    return dict(
        name="werewolf-harness-group",
        target=dict(
            source=str(Path(source).resolve()),
            context=str(CONTEXT),
            include=["agents/**", "context/**"],
            adapter=dict(
                module="corsi.adapters.target.games.werewolf",
                name="Target",
                config=dict(
                    mode=mode,
                    decision_seconds=decision_seconds,
                    game_seconds=game_seconds,
                    resource_directory=resource_directory,
                    resource_slots=rollout_workers,
                ),
            ),
        ),
        scope=dict(editable=["agents/**/harness.json"], readonly=["context/**"]),
        orchestrator=dict(
            use='artifact_group',
            config=dict(
                num_agents=len(LANES), optimization_workers=optimizer_workers,
                rollout_workers=rollout_workers, persistent_sessions=False,
            ),
            operators=dict(
                optimize=dict(
                    use='artifact_single_agent',
                    config=dict(
                        timeout=optimize_seconds + 120, max_log_bytes=4 * 1024 * 1024,
                        role_agents=role_agents or agents,
                    ),
                ),
                filter=dict(use='resource_guard'),
                gate=dict(
                    use="group_lexicographic",
                    config=dict(
                        criteria=[dict(metric="{agent}.balanced_win_rate", direction="maximize")]
                    ),
                ),
            ),
        ),
        loop=dict(
            max_attempts=rounds,
            stage_timeout=optimize_seconds + 180,
            max_retries=0,
            scheduling=dict(
                quotas=dict(
                    search=dict(frontier=max(optimizer_workers, rollout_workers)),
                    compute=dict(slots=max(optimizer_workers * 2, rollout_workers, 4)),
                ),
            ),
        ),
        evaluation=dict(
            benchmark=dict(use="werewolf", config=dict(cohorts=games // len(LANES))),
            primary_metric=LANES[0]["id"] + ".balanced_win_rate",
            execution_timeout=game_seconds + 30,
            grading_timeout=15,
            total_timeout=max((game_seconds + 60) * games, 600),
            recovery=dict(max_retries=0),
        ),
    )


async def evolve(output, *, rounds=10, optimize_seconds=1800, evaluation_games=6,
                 decision_seconds=120, game_seconds=3600, stop=None, on_progress=None, on_game=None,
                 match_workers=1, optimizer_workers=2, warmup_from=None):
    if warmup_from is not None:
        raise ValueError(
            "Legacy warmup reuse is not a managed group resume; use the saved Recipe run instead"
        )
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    source = output / 'task'
    shutil.copytree(SEED, source, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    context = output / 'context'
    shutil.copytree(CONTEXT, context, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    runtime_file = context / 'runtime.json'
    runtime = json.loads(runtime_file.read_text(encoding='utf-8'))
    runtime.update(decision_seconds=decision_seconds, game_seconds=game_seconds)
    runtime_file.write_text(json.dumps(runtime, ensure_ascii=False, indent=2), encoding='utf-8')
    config = recipe(
        source,
        rounds=rounds,
        games=evaluation_games,
        optimize_seconds=optimize_seconds,
        decision_seconds=decision_seconds,
        game_seconds=game_seconds,
        optimizer_workers=optimizer_workers,
        rollout_workers=match_workers,
    )
    config['target']['context'] = str(context)
    path = output / 'recipe.yaml'
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding='utf-8')
    report = dict(status='running', rounds=[], active=dict(phase='managed_prepare'),
                  lineup={lane['id']: None for lane in LANES}, run=str(output / 'run'))

    def publish():
        (output / 'report.json').write_text(json.dumps(report), encoding='utf-8')
        if on_progress:
            on_progress(report)
    publish()
    for command in (['prepare', '--recipe', str(path), '--output', str(output / 'run')],
                    ['run', '--resume', '--output', str(output / 'run')]):
        runner = ProcessRun()
        report['active'] = dict(phase='managed_' + command[0])
        publish()
        call = asyncio.create_task(runner.execute([sys.executable, '-m', 'corsi', *command], b'',
            cwd=Path(__file__).parents[3], env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'),
            timeout=31 * 24 * 3600, output_limit=16 * 1024 * 1024, merge_stderr=True))
        try:
            last_poll = 0
            while not call.done():
                if stop and stop():
                    call.cancel()
                    await asyncio.gather(call, return_exceptions=True)
                    if runner.cleanup_error:
                        raise RuntimeError('Managed group cancellation cleanup unconfirmed')
                    report['status'] = 'cancelled'
                    publish()
                    return report
                if command[0] == 'run' and time.monotonic() - last_poll > 3:
                    report.update(project(output / 'run'))
                    last_poll = time.monotonic()
                    publish()
                await asyncio.sleep(.2)
            stdout, _ = await call
        except BaseException:
            if not call.done():
                call.cancel()
                await asyncio.gather(call, return_exceptions=True)
            report['status'] = 'failed'
            publish()
            raise
        log_path = output / f"{command[0]}.log"
        log_path.write_bytes(stdout)
        if runner.process.returncode or runner.cleanup_error:
            report['status'] = 'failed'
            publish()
            raise RuntimeError(f'Managed group {command[0]} failed; inspect {log_path}')
    report.update(project(output / 'run'), active=None)
    report['status'] = 'completed' if len(report['rounds']) == rounds else 'stopped'
    # The framework archive/result is authoritative; this is a frontend status projection.
    publish()
    return report
