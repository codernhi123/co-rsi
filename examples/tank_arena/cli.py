"""Local demo and standalone replay viewer; no model is needed for a match."""

import argparse
import asyncio
import gzip
import json
import os
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from corsi.adapters.benchmark.games.tank import rules
from corsi.adapters.benchmark.games.tank.rules import ROLES
from corsi.substrate.process.node_runtime import game_environment
from corsi.substrate.process.supervision import ProcessRun

HERE = Path(__file__).resolve().parent
CONTEXT = Path(rules.__file__).parent / "context"


def render(replay, destination):
    path = Path(replay)
    with (gzip.open(path, 'rt', encoding='utf-8') if path.suffix == '.gz' else path.open(encoding='utf-8')) as stream:
        data = json.load(stream)
    template = (CONTEXT / "viewer.html").read_text(encoding="utf-8")
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        template.replace("__REPLAY_DATA__", json.dumps(data).replace("<", "\\u003c")),
        encoding="utf-8",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="Run four seed policies without model calls")
    demo.add_argument("--output", type=Path, required=True)
    demo.add_argument("--seed", type=int, default=17)
    demo.add_argument("--max-ticks", type=int, default=1200)
    replay = commands.add_parser("render", help="Render an archived replay.json")
    replay.add_argument("replay", type=Path)
    replay.add_argument("--output", type=Path, required=True)
    serve = commands.add_parser(
        "serve", help="Serve a demo or rendered replay directory on loopback"
    )
    serve.add_argument("--directory", type=Path, required=True)
    serve.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.command == "render":
        render(args.replay, args.output)
        print(args.output.resolve())
    elif args.command == "serve":
        from functools import partial

        server = ThreadingHTTPServer(
            ("127.0.0.1", args.port),
            partial(SimpleHTTPRequestHandler, directory=str(args.directory.resolve())),
        )
        print(f"http://127.0.0.1:{server.server_port}/replay.html", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    else:
        args.output.mkdir(parents=True, exist_ok=True)
        task = HERE / "seed"
        request = dict(
            seed=args.seed,
            rules=dict(max_ticks=args.max_ticks),
            output=str(args.output.resolve()),
            roster=[
                dict(
                    id=role, source=(task / f"agents/{role}/policy.js").read_text(encoding="utf-8")
                )
                for role in ROLES
            ],
        )
        run = ProcessRun()
        stdout, stderr = asyncio.run(run.execute([sys.executable, str(CONTEXT / "match.py")],
            json.dumps(request).encode(), cwd=task, env=game_environment(dict(os.environ)), timeout=180,
            output_limit=1024 * 1024, fail_on_output_limit=True))
        if run.process.returncode or not run.state.get("scope_closed"):
            raise RuntimeError(stderr.decode(errors="replace"))
        render(args.output / "replay.json", args.output / "replay.html")
        print(stdout.decode().strip())
        print("Viewer:", (args.output / "replay.html").resolve())


if __name__ == "__main__":
    main()
