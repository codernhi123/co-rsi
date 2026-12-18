# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real live Docker E2E acceptance checks for SandboxAgentTarget + HarborBenchmark."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from adapters.benchmarks.harbor import DockerCliImageBuilder, HarborBenchmark
from adapters.targets.sandbox_agent import SandboxAgentTarget
from corsi.contracts.benchmark import Task
from corsi.substrate.sandbox.backends.docker_backend import DockerSandboxBackend
from corsi.substrate.sandbox.control.ledger import ExecutionLedger
from corsi.substrate.sandbox.control.runner import SandboxRunner
from corsi.substrate.sandbox.control.session import (
    ManagedSandboxSession,
    reset_active_sandbox_session,
    set_active_sandbox_session,
)
from corsi.substrate.sandbox.docker_api import DockerAPI
from corsi.substrate.sandbox.egress.vault import EgressVaultServer
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.replay import ReplayRequest, chat_json_response, dynamic_replay_server

pytestmark = pytest.mark.live_env

_REPO_ROOT = Path(__file__).resolve().parents[4]


def _docker_available() -> bool:
    try:
        info = DockerAPI().json("GET", "/version")
    except Exception:  # noqa: BLE001
        return False
    return isinstance(info, dict) and bool(info.get("Version") or info.get("ApiVersion"))


class _LiveContext:
    def __init__(self, directory: Path, *, run_id: str = "run-harbor-live") -> None:
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id
        self.root_id = "root-live"
        self.config: dict[str, Any] = {}
        self.dispatch = None

    def write_bytes(self, rel_path: str, data: bytes) -> dict[str, str]:
        stored_path = f"preparation/{rel_path}" if rel_path.startswith(("public/", "private/")) else rel_path
        dest = self.directory / stored_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return {"path": stored_path, "sha256": hashlib.sha256(data).hexdigest()}

    def write_artifact(self, rel_path: str, data: bytes) -> dict[str, str]:
        return self.write_bytes(rel_path, data)

    def read_artifact(self, ref: dict[str, str]) -> bytes:
        return (self.directory / ref["path"]).read_bytes()

    def read_execution_artifact(self, result: dict[str, Any], name: str) -> bytes:
        ref = (result.get("result_artifacts") or {}).get(name)
        assert isinstance(ref, dict) and ref in (result.get("artifacts") or [])
        data = (self.directory / ref["path"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == ref["sha256"]
        return data


def _list_corsi_container_ids(execution_id: str) -> list[str]:
    filters = json.dumps({"label": [f"corsi.execution={execution_id}"]})
    from urllib.parse import quote

    rows = DockerAPI().json("GET", f"/containers/json?all=1&filters={quote(filters)}")
    if isinstance(rows, list):
        return [str(row.get("Id", "")) for row in rows]
    return []


def _list_snapshot_images(prefix: str = "corsi-snap:") -> list[str]:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return []
    listed = subprocess.run(
        [docker_bin, "images", "--format", "{{.Repository}}:{{.Tag}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return [line.strip() for line in listed.stdout.splitlines() if line.strip().startswith(prefix)]


def _remove_images_by_prefix(prefix: str) -> None:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return
    for ref in _list_snapshot_images(prefix):
        subprocess.run([docker_bin, "rmi", "-f", ref], capture_output=True, check=False)


@pytest.mark.skipif(not _docker_available(), reason="Requires live Docker daemon")
def test_live_docker_dockerfile_build_freeze_and_snapshot_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream_secret = "sk-real-live-secret-123"
    seen_auths: list[str] = []
    before_snaps = set(_list_snapshot_images())

    def _respond_live(req: ReplayRequest) -> dict[str, Any]:
        auth = str(req.raw_headers.get("Authorization") or req.headers.get("authorization") or "")
        seen_auths.append(auth)
        if auth != f"Bearer {upstream_secret}":
            return {"status": 401, "body_json": {"error": "unauthorized"}}
        return {
            "status": 200,
            "body_json": chat_json_response(
                message={"role": "assistant", "content": "hello"},
                usage={"prompt_tokens": 11, "completion_tokens": 4, "total_tokens": 15},
                model="live-test",
                response_id="cmpl-live-1",
            ),
        }

    built_image_id: str | None = None
    exec_id = "exec-live-snap-1"
    task_dir = tmp_path / "live-task"
    (task_dir / "environment").mkdir(parents=True)
    (task_dir / "tests").mkdir(parents=True)
    (task_dir / "task.toml").write_text(
        'version = "1.0"\n\n[verifier]\nallow_internet = false\nreward_path = "logs/verifier/reward.txt"\n',
        encoding="utf-8",
    )
    (task_dir / "instruction.md").write_text("Write hello to answer.txt.\n", encoding="utf-8")
    (task_dir / "environment" / "Dockerfile").write_text(
        "FROM python:3.11.5-slim\nRUN echo baked-ok > /opt/baked_env.txt\n",
        encoding="utf-8",
    )

    try:
        with (
            dynamic_replay_server(_respond_live, model="live-test") as replay,
            EgressVaultServer(host="0.0.0.0", port=0) as vault,
        ):
            verifier_sh = (
                "#!/bin/sh\n"
                "set -eu\n"
                'test "$(cat /tmp/outside_workspace_state.txt)" = "preserved-by-snapshot"\n'
                "for p in /proc/[0-9]*; do\n"
                '  cmd=$(tr "\\0" " " < "$p/cmdline" 2>/dev/null || true)\n'
                '  case "$cmd" in *sleep\\ 300*) echo "rogue sleep alive" >&2; exit 1 ;; esac\n'
                "done\n"
                f"python3 -c \"import socket, sys; s=socket.socket();\ns.settimeout(1.0)\ntry:\n s.connect(('host.docker.internal', {vault.port}))\nexcept OSError:\n sys.exit(0)\nsys.exit(1)\"\n"
                "mkdir -p logs/verifier\n"
                'if [ -f answer.txt ] && [ "$(cat answer.txt)" = "hello" ]; then\n'
                "  printf '1.0\\n' > logs/verifier/reward.txt\n"
                "else\n"
                "  printf '0.0\\n' > logs/verifier/reward.txt\n"
                "fi\n"
            )
            (task_dir / "tests" / "test.sh").write_text(verifier_sh, encoding="utf-8")

            run_dir = tmp_path / "run"
            cfg = HarborBenchmark.resolve_config(
                {
                    "path": str(task_dir),
                    "counts": {"train": 1},
                    "build_images": True,
                    "isolation_level": "runc",
                },
                base_dir=tmp_path,
            )
            ctx = _LiveContext(run_dir)
            builder = DockerCliImageBuilder(tag_prefix="corsi-harbor-live-test")
            prepared = HarborBenchmark.prepare(cfg, ctx, image_resolver=builder)
            built_image_id = prepared["conditions"]["grading"]["settings"]["images"]["live-task"]
            assert isinstance(built_image_id, str) and built_image_id.startswith("sha256:")

            bench = HarborBenchmark.create(prepared, ctx)
            t_rec = prepared["tasks"][0]
            task = Task(
                task_id=t_rec["task_id"],
                content_id=t_rec["content_id"],
                split=t_rec["split"],
                public_input=t_rec["public_input"],
                execution_input=t_rec["execution_input"],
            )

            agent_py = (
                "import json, os, subprocess, urllib.request\n"
                "from pathlib import Path\n"
                "assert Path('/opt/baked_env.txt').read_text().strip() == 'baked-ok'\n"
                "tok = os.environ['CORSI_EGRESS_TOKEN']\n"
                "assert tok.startswith('corsi-lease-') and tok != 'sk-real-live-secret-123'\n"
                "assert os.environ['OPENAI_API_KEY'] == tok\n"
                "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                "req = urllib.request.Request(\n"
                "    os.environ['OPENAI_BASE_URL'].rstrip('/') + '/chat/completions',\n"
                "    data=json.dumps({'model': 'live-test', 'messages': [{'role': 'user', 'content': 'hi'}]}).encode(),\n"
                "    headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {tok}'},\n"
                ")\n"
                "with opener.open(req, timeout=10) as resp:\n"
                "    body = json.loads(resp.read().decode())\n"
                "answer = body['choices'][0]['message']['content']\n"
                "Path('/tmp/outside_workspace_state.txt').write_text('preserved-by-snapshot\\n')\n"
                "subprocess.Popen(['sleep', '300'], start_new_session=True)\n"
                "print('leaked-output', 'sk-real-live-secret-123')\n"
                "Path('/workspace/answer.txt').write_text(f'{answer}\\n')\n"
            ).encode()

            seed_dir = tmp_path / "seed"
            (seed_dir / "agent").mkdir(parents=True)
            (seed_dir / "agent" / "solve.py").write_bytes(agent_py)
            store = SnapshotStore(run_dir, FileRules(lambda _: True, "sandbox-candidate"), create=True, run_id="run-live-1")
            snapshot = store.capture(seed_dir, ["agent/solve.py"])

            monkeypatch.setenv("LIVE_UPSTREAM_BASE", replay.base_url)
            monkeypatch.setenv("LIVE_UPSTREAM_KEY", upstream_secret)
            monkeypatch.setenv("LIVE_UPSTREAM_MODEL", "live-test")
            monkeypatch.setenv("CORSI_EXECUTION_ID", exec_id)

            target = SandboxAgentTarget.from_runtime(
                {
                    "agent_argv": ["python3", "/workspace/agent/solve.py"],
                    "sandbox_backend": "docker",
                    "isolation_level": "runc",
                    "handoff_mode": "snapshot",
                    "candidate_network_mode": "egress-gateway",
                    "allow_loopback_upstream": True,
                    "base_url_env": "LIVE_UPSTREAM_BASE",
                    "api_key_env": "LIVE_UPSTREAM_KEY",
                    "model_env": "LIVE_UPSTREAM_MODEL",
                    "required_files": ["agent/solve.py"],
                },
                {
                    "directory": str(run_dir),
                    "run_id": "run-live-1",
                    "public_artifacts": prepared["public_artifacts"],
                    "conditions": prepared["conditions"]["execution"],
                },
            )

            backend = DockerSandboxBackend(default_level="runc")
            live_cap = asyncio.run(backend.probe_capacity())
            assert live_cap.backend_type == "docker_runc"
            assert live_cap.healthy is True
            assert live_cap.available_cpu_cores is not None and live_cap.available_cpu_cores >= 1.0
            assert live_cap.available_memory_bytes is not None and live_cap.available_memory_bytes > 0

            ledger = ExecutionLedger(tmp_path / "live_ledger.sqlite3")
            session = ManagedSandboxSession(
                backend_name="docker",
                backend=backend,
                ledger=ledger,
                vault=vault,
                runner=SandboxRunner(backend, ledger, vault=vault),
            )
            tok = set_active_sandbox_session(session)
            try:
                target_res = target.execute(snapshot.snapshot_id, task, timeout=60.0)
                assert target_res["status"] == "completed"
                assert target_res["output"]["handoff_mode"] == "snapshot"
                assert target_res["token_usage"]["usage"] == {"input_tokens": 11, "output_tokens": 4}
                assert target_res["token_usage"]["call_count"] == 1

                graded = bench.grade(
                    task,
                    {
                        "status": "completed",
                        "snapshot_id": snapshot.snapshot_id,
                        "payload": target_res["output"],
                        "artifacts": target_res["artifacts"],
                        "result_artifacts": target_res["result_artifacts"],
                    },
                    timeout=60.0,
                )
            finally:
                reset_active_sandbox_session(tok)
                ledger.close()

            assert graded["scores"] == {"reward": 1.0}
            assert seen_auths == [f"Bearer {upstream_secret}"]
            assert isinstance(graded.get("public_feedback"), dict)
            assert upstream_secret not in json.dumps(graded["public_feedback"])
            assert _list_corsi_container_ids(exec_id) == []
            assert set(_list_snapshot_images()) == before_snaps
    finally:
        if built_image_id:
            _remove_images_by_prefix("corsi-harbor-live-test-")


def _run_corsi_cli(args: list[str], output_dir: Path) -> dict[str, Any]:
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{_REPO_ROOT / 'src'}{os.pathsep}{_REPO_ROOT}"
    proc = subprocess.run(
        [sys.executable, "-m", "corsi", *args, "--output", str(output_dir), "--format", "json"],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, f"CLI {args} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


@pytest.mark.skipif(not _docker_available(), reason="Requires live Docker daemon")
def test_live_docker_cli_prepare_evaluate_report_end_to_end(tmp_path: Path) -> None:
    before_ids = {str(c.get("Id", "")) for c in DockerAPI().json("GET", "/containers/json?all=1")}
    before_snaps = set(_list_snapshot_images())
    run_ok = tmp_path / "run-ok"
    recipe_path = _REPO_ROOT / "examples" / "harbor" / "recipe.yaml"
    prep = _run_corsi_cli(["prepare", "--recipe", str(recipe_path)], run_ok)
    root_id = prep["root_id"]

    ev = _run_corsi_cli(
        ["evaluate", "--snapshot", root_id, "--split", "val", "--evaluation-id", "live-ok"],
        run_ok,
    )
    assert ev["metrics"] == {"reward": 1.0, "tokens": 0}
    assert ev["items"][0]["status"] == "graded"

    rep = _run_corsi_cli(["report"], run_ok)
    assert rep["complete_read"] is True
    assert rep["evaluations"][0]["metrics"] == {"reward": 1.0, "tokens": 0}

    # Verify failing candidate answer produces deterministic 0.0 reward end-to-end.
    bad_dir = tmp_path / "bad-case"
    (bad_dir / "seed" / "agent").mkdir(parents=True)
    (bad_dir / "seed" / "agent" / "solve.sh").write_text(
        "#!/bin/sh\nprintf 'wrong\\n' > answer.txt\n", encoding="utf-8"
    )
    recipe_data = yaml.safe_load(recipe_path.read_text(encoding="utf-8"))
    recipe_data["evaluation"]["benchmark"]["config"]["path"] = str(
        (_REPO_ROOT / "tests" / "fixtures" / "harbor" / "smoke" / "hello").resolve()
    )
    bad_recipe = bad_dir / "recipe.yaml"
    bad_recipe.write_text(yaml.safe_dump(recipe_data), encoding="utf-8")

    run_bad = tmp_path / "run-bad"
    prep_bad = _run_corsi_cli(["prepare", "--recipe", str(bad_recipe)], run_bad)
    ev_bad = _run_corsi_cli(
        ["evaluate", "--snapshot", prep_bad["root_id"], "--split", "val", "--evaluation-id", "live-bad"],
        run_bad,
    )
    assert ev_bad["metrics"] == {"reward": 0.0, "tokens": 0}
    assert ev_bad["items"][0]["status"] == "graded"
    after_ids = {str(c.get("Id", "")) for c in DockerAPI().json("GET", "/containers/json?all=1")}
    assert after_ids == before_ids
    assert set(_list_snapshot_images()) == before_snaps
