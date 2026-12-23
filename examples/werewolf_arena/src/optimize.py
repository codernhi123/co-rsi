# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compatibility entry: evolution is owned by the generic managed group pipeline."""
import gzip
import json
import hashlib
from pathlib import Path
from corsi.adapters.benchmark.games.werewolf.context.game.game import Game, LANES
from corsi.adapters.benchmark.games.werewolf.context.game.harness import digest, publish, runtime_fingerprint
from .managed import evolve


def reuse_training_history(source, output, products):
    """Reuse completed native training data only, after replaying the current judge."""
    source, output = Path(source), Path(output)
    paths = [source] if source.is_file() else sorted([*source.rglob('replay.json'), *source.rglob('replay.json.gz')])
    if not 1 <= len(paths) <= 32:
        raise ValueError('Training history must contain 1..32 completed replay files')
    records, origins = [], []
    expected = {lane: digest(product) for lane, product in products.items()}
    for index, path in enumerate(paths):
        if not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
            raise ValueError('Invalid training replay')
        raw = path.read_bytes()
        if path.name.endswith('.gz'):
            with gzip.open(path, 'rb') as stream:
                decoded = stream.read(16 * 1024 * 1024 + 1)
            if len(decoded) > 16 * 1024 * 1024:
                raise ValueError('Training replay exceeds size limit')
        else:
            decoded = raw
        record = json.loads(decoded)
        if record.get('mode') != 'native' or record.get('products') != expected:
            raise ValueError('Training history must use native players and the initial product identities')
        if any(event['kind'] == 'fault' for event in record['events']):
            raise ValueError('Warmup reuse requires a fault-free completed game')
        game = Game(record['seed'], roles=record['roles'], lineup=record['lineup'],
                    game_id=record['view']['game_id'])
        backends = set()
        for event in record['events']:
            if event['kind'] != 'decision':
                continue
            evidence = event.get('evidence', {})
            backend = game.lineup[event['seat']]['backend']
            if evidence.get('backend') != backend or evidence.get('error'):
                raise ValueError('Training history is missing native decision evidence')
            backends.add(backend)
            game.submit(event['seat'], event['action'], evidence=evidence)
        same_result = game.winner is not None and game.winner == record['winner'] and game.reason == record['reason']
        if not same_result or backends != {lane['backend'] for lane in LANES}:
            raise ValueError('Training replay does not reproduce the declared result with the current judge')
        publish(output / f'history-{index:03d}.json', record)
        records.append(record)
        origins.append({'source': str(path), 'sha256': hashlib.sha256(raw).hexdigest()})
    publish(output / 'report.json', {'complete': True, 'kind': 'reused_training_history',
        'completed': len(records), 'planned': len(records), 'origins': origins,
        'rule_sha256': runtime_fingerprint()['game.py'], 'formal_scores_reused': False})
    return records


def training_record(record):
    """Expose each game fact once; keep transport/token audits in the run archive."""
    return {**{key: record[key] for key in ('seed', 'roles', 'lineup', 'winner', 'reason')},
            'events': [{key: value for key, value in event.items() if key != 'evidence'}
                       for event in record['events']]}


