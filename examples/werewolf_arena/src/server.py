# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Loopback-first arena server. No credentials, private events or paths in public APIs."""
import asyncio
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse
from .arena import play
from corsi.adapters.benchmark.games.werewolf.context.game.game import Game, LANES
from corsi.adapters.benchmark.games.werewolf.context.game.harness import dumps, publish

STATIC = Path(__file__).resolve().parents[1] / 'web'


def checked_config(body):
    allowed = {
        'mode', 'games', 'rounds', 'optimize_seconds', 'decision_seconds', 'game_seconds', 'evaluation_games',
    }
    if not isinstance(body, dict) or set(body) - allowed:
        raise ValueError('Unknown configuration field')
    config = dict(mode='preview', games=1, rounds=5, optimize_seconds=1800,
                  decision_seconds=120, game_seconds=3600, evaluation_games=6)
    config.update(body)
    if config['mode'] not in {'preview', 'native'}:
        raise ValueError('Unknown mode')
    bounds = dict(games=(1, 32), rounds=(1, 50), optimize_seconds=(5, 3600),
                  decision_seconds=(1, 120), game_seconds=(10, 3600), evaluation_games=(6, 120))
    for key, (low, high) in bounds.items():
        if type(config[key]) is not int or not low <= config[key] <= high:
            raise ValueError(f'{key} must be an integer in {low}..{high}')
    if config['evaluation_games'] % len(LANES):
        raise ValueError('evaluation_games must be a multiple of the seat count')
    return config


class Arena:
    def __init__(self, output):
        self.output = Path(output).resolve()
        self.output.mkdir(parents=True, exist_ok=True)
        self.lock, self.gate, self.cancel = threading.RLock(), threading.Event(), threading.Event()
        self.gate.set()
        self.config, self.game, self.thread = checked_config({}), Game(20261123), None
        self.completed, self.speed, self.status, self.error = [], 1, 'ready', None
        self.optimization = None
        self.decision_started = None

    def state(self, seat=None, reveal=False):
        with self.lock:
            view = self.game.view(seat, reveal=reveal)
            # Avoid disclosing the sequence and actor identity of secret night actions.
            if view['phase'].startswith('night_'):
                view['phase'] = 'night'
                view['actor'] = self.game.actor if seat == self.game.actor else None
            for event in view['events']:
                if event['phase'].startswith('night_'):
                    event['phase'] = 'night'
            view.update(status=self.status, config=self.config, completed=len(self.completed),
                        paused=not self.gate.is_set(), speed=self.speed, error=self.error,
                        optimization=self.public_report(),
                        remaining_seconds=max(
                            0, self.config['decision_seconds'] - (time.monotonic() - self.decision_started)
                        )
                        if self.decision_started and self.status == 'playing' else None,
                        native_available=all(
                            os.environ.get(k) for k in ('OPENAI_API_KEY', 'OPENAI_BASE_URL', 'MODEL_NAME')
                        ),
                        history=[
                            {'id': i, 'winner': r['winner'], 'reason': r['reason'], 'mode': r['mode']}
                            for i, r in enumerate(self.completed)
                        ])
            return view

    def public_report(self):
        if not self.optimization:
            return None
        # Reports displayed in browser contain scores and versions, not native traces.
        r = self.optimization
        return deepcopy({k: r[k] for k in ('status', 'rounds', 'lineup', 'active', 'error') if k in r})

    def start(self, body, *, optimize=False):
        config = checked_config(body)
        if (config['mode'] == 'native' or optimize) and not all(
            os.environ.get(k) for k in ('OPENAI_API_KEY', 'OPENAI_BASE_URL', 'MODEL_NAME')
        ):
            raise ValueError('真实后端尚未配置，请通过本地Docker启动脚本加载已有模型配置。')
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise ValueError('当前任务仍在运行，请先停止并等待结束。')
            self.config, self.completed, self.error = config, [], None
            self.cancel.clear()
            self.gate.set()
            self.optimization = None
            identity = time.strftime('%Y%m%d-%H%M%S') + '-' + secrets.token_hex(3)
            folder = self.output / identity
            self.status = 'optimizing' if optimize else 'playing'
            self.thread = threading.Thread(target=self.optimize if optimize else self.run,
                args=(folder,), daemon=True)
            self.thread.start()
        return {'started': True}

    def update_game(self, game):
        with self.lock:
            # Deep copy is a short atomic publication; readers never see mutations.
            self.game = deepcopy(game)
            self.decision_started = time.monotonic()

    def run(self, folder):
        try:
            publish(folder / 'config.json', self.config)
            for number in range(self.config['games']):
                if self.cancel.is_set():
                    break
                plan = {'seed': secrets.randbits(32), 'index': number, 'id': f'{folder.name}-{number}'}
                record = asyncio.run(play(plan, mode=self.config['mode'],
                    decision_seconds=self.config['decision_seconds'], game_seconds=self.config['game_seconds'],
                    work=folder / f'game-{number:03d}', on_update=self.update_game,
                    pace=lambda: .65 / self.speed if self.config['mode'] == 'preview' else 0,
                    gate=self.gate, stop=self.cancel.is_set))
                with self.lock:
                    self.completed.append(record)
                publish(folder / 'summary.json', {'completed': len(self.completed), 'mode': self.config['mode'],
                                                  'winners': [r['winner'] for r in self.completed]})
            self.status = 'cancelled' if self.cancel.is_set() else 'completed'
        except BaseException as exc:
            self.status, self.error = 'failed', type(exc).__name__
        finally:
            self.decision_started = None

    def optimize(self, folder):
        from .optimize import evolve

        def progress(report):
            with self.lock:
                self.optimization = deepcopy(report)
        try:
            asyncio.run(evolve(folder, rounds=self.config['rounds'], optimize_seconds=self.config['optimize_seconds'],
                evaluation_games=self.config['evaluation_games'], decision_seconds=self.config['decision_seconds'],
                game_seconds=self.config['game_seconds'], stop=self.cancel.is_set, on_progress=progress,
                on_game=self.update_game))
            self.status = self.optimization['status']
        except BaseException as exc:
            self.status, self.error = 'failed', type(exc).__name__


def serve(host, port, output):
    arena = Arena(output)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send_json(self, value, status=200):
            raw = dumps(value).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            try:
                if parsed.path == '/api/state':
                    seat = int(query['seat'][0]) if 'seat' in query else None
                    self.send_json(arena.state(seat, query.get('reveal') == ['1']))
                    return
                if parsed.path == '/api/replay':
                    index = int(query.get('id', ['-1'])[0])
                    if index < 0 or index >= len(arena.completed):
                        raise ValueError('Replay not found')
                    self.send_json(arena.completed[index])
                    return
                name = {'/': 'index.html', '/app.js': 'app.js', '/style.css': 'style.css'}.get(parsed.path)
                if not name:
                    self.send_json({'error': 'not_found'}, 404)
                    return
                raw = (STATIC / name).read_bytes()
                self.send_response(200)
                content_types = {
                    'html': 'text/html; charset=utf-8',
                    'js': 'text/javascript; charset=utf-8',
                    'css': 'text/css; charset=utf-8',
                }
                self.send_header('Content-Type', content_types[name.rsplit('.', 1)[1]])
                self.send_header('Content-Length', str(len(raw)))
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.end_headers()
                self.wfile.write(raw)
            except (ValueError, KeyError):
                self.send_json({'error': 'invalid_request'}, 400)

        def do_POST(self):  # noqa: N802
            # Same-origin JSON requests only; do not let arbitrary sites start paid jobs.
            host_name = self.headers.get('Host', '').split(':', 1)[0]
            allowed_origins = {None, f'http://{self.headers.get("Host")}'}
            if host_name not in {'127.0.0.1', 'localhost'} or self.headers.get('Origin') not in allowed_origins:
                self.send_json({'error': 'origin_rejected'}, 403)
                return
            if not self.headers.get('Content-Type', '').startswith('application/json'):
                self.send_json({'error': 'json_required'}, 415)
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 4096:
                    raise ValueError('Invalid request size')
                body = json.loads(self.rfile.read(length))
                if self.path in {'/api/start', '/api/optimize'}:
                    self.send_json(arena.start(body, optimize=self.path == '/api/optimize'))
                    return
                with arena.lock:
                    if self.path == '/api/pause':
                        arena.gate.clear() if arena.gate.is_set() else arena.gate.set()
                    elif self.path == '/api/stop':
                        arena.cancel.set()
                        arena.gate.set()
                    elif self.path == '/api/speed' and body.get('speed') in {1, 2, 4, 8}:
                        arena.speed = body['speed']
                    else:
                        raise ValueError('Unknown operation')
                self.send_json({'ok': True})
            except (ValueError, TypeError, KeyError) as exc:
                self.send_json({'error': str(exc)}, 400)
    httpd = ThreadingHTTPServer((host, port), Handler)
    sys.stdout.write(f'Werewolf Arena: http://{host}:{port}\n')
    sys.stdout.flush()
    try:
        httpd.serve_forever()
    finally:
        arena.cancel.set()
        arena.gate.set()
        httpd.server_close()

