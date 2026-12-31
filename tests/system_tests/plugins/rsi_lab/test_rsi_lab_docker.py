# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Opt-in real Docker acceptance through the Lab request router.

CORSI_LAB_TEST_IMAGE=corsi-rsi-lab:acceptance python -m pytest tests/system_tests/plugins/rsi_lab/test_rsi_lab_docker.py
No credentials, dataset download, real model, or production registry changes.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
import yaml

from tests.support.paths import PROJECT
from tests.support.recipe import make_config

IMAGE = os.environ.get("CORSI_LAB_TEST_IMAGE")
pytestmark = [
    pytest.mark.live_env,
    pytest.mark.skipif(not IMAGE, reason="Set CORSI_LAB_TEST_IMAGE for real Docker Lab acceptance"),
]


# Docker Desktop can spend more than a minute mounting and preparing the fixture.
def wait_for(check, timeout=180 if os.name == "nt" else 70):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        result = check()
        if result:
            return result
        time.sleep(0.15)
    raise AssertionError("Lab/Docker did not reach the expected state before timeout")


def test_concurrent_interrupt_resume_and_cold_gateway_view(tmp_path_factory, monkeypatch):
    executable = shutil.which("docker")
    if executable is None:
        pytest.fail("CORSI_LAB_TEST_IMAGE is set but the Docker CLI was not found")
    docker = str(Path(executable).absolute())

    spec = importlib.util.spec_from_file_location("lab_docker_api", PROJECT / "plugins/rsi-lab/tools/rsi_lab_api.py")
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    core = api.load_core()
    monkeypatch.setattr(core, "resolve_env_file", lambda root, payload=None: None)
    root = tmp_path_factory.mktemp("lab")
    shutil.copytree(PROJECT / "corsi", root / "corsi", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(
        Path(__file__).with_name("docker_acceptance_components.py"),
        root / "corsi/orchestration/rsi_lab_acceptance.py",
    )
    with (root / "corsi/orchestration/orchestrator/__init__.py").open("a") as stream:
        stream.write('\nBUILTINS["lab_acceptance"] = "corsi.orchestration.rsi_lab_acceptance"\n')
    (root / "examples").mkdir()
    shutil.copy(
        PROJECT / "tests/fixtures/experiment-profiles/searchqa-smoke.yaml",
        root / "examples/acceptance.yaml",
    )
    name = "lab-test-" + uuid.uuid4().hex[:10]
    run_root = root / "local_runs" / name
    inputs = run_root / "input"
    inputs.mkdir(parents=True)
    config = make_config(inputs)
    module = "corsi.orchestration.rsi_lab_acceptance"
    config["target"]["adapter"] = dict(module=module, name="Target")
    config["evaluation"]["benchmark"] = dict(module=module, name="Benchmark")
    config["worker"] = dict(client=dict(module=module, name="OfflineModel"), provider="test", model_name="offline-lab")
    config["orchestrator"]["use"] = "lab_acceptance"
    config["orchestrator"]["config"] = dict(directory="/work/controls", serial=False)
    config["orchestrator"]["operators"]["diagnose"] = dict(module=module, name="Diagnose")
    config["loop"].update(
        max_retries=1,
        stage_timeout=240,
        total_timeout=600,
        scheduling=dict(quotas=dict(search=dict(frontier=2), compute=dict(slots=2))),
    )
    (inputs / "recipe.yaml").write_text(yaml.safe_dump(config, sort_keys=False))

    def dispatch(method, route, **params):
        result = api.dispatch(method, route, body=dict(root=str(root), **params))
        assert result["success"], result
        return result

    def detail():
        return dispatch("GET", "/api/run", name=name)

    def call_result(call_id):
        page = dispatch("GET", "/api/call-record", name=name, call_id=call_id, part="result")
        assert page["part"] == "result" and not page["has_more"]
        return json.loads(page["text"])

    def phase(expected):
        value = detail()
        actual = {c["call_id"]: c["status"] for c in value["calls"]}
        return value if actual == expected else None

    container = f"rsi-step-{core.models.storage.project_id(root)}-{name}-run"
    try:
        dispatch(
            "POST",
            "/api/start",
            run_name=name,
            experiment="examples/acceptance.yaml",
            image=IMAGE,
            steps=["init", "run"],
            dry_run=False,
            confirm=True,
        )
        active = wait_for(lambda: phase(dict(A="completed", B="running")))
        assert active["phase"]["concurrency"] == dict(max_operator_calls=2, max_active_workers=2)
        first_a = call_result("A")
        # Independent process has no Gateway Popen or thread registry.
        reader = """import importlib.util,json,sys
from pathlib import Path
spec=importlib.util.spec_from_file_location('cold_lab',sys.argv[1])
api=importlib.util.module_from_spec(spec); spec.loader.exec_module(api)
print(json.dumps(api.dispatch('GET','/api/run',body=dict(root=sys.argv[2],name=sys.argv[3]))))
"""
        # Hand the temporary workspace to the cold Gateway, just as on server shutdown.
        api.load_ownership().release_all()
        cold = subprocess.run(
            [
                sys.executable,
                "-c",
                reader,
                str(PROJECT / "plugins/rsi-lab/tools/rsi_lab_api.py"),
                str(root),
                name,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        cold_detail = json.loads(cold.stdout)
        assert cold_detail["success"], cold_detail
        assert cold_detail["execution"] == dict(status="running", source="container")
        core.claim_workspace(root)
        subprocess.run(
            [
                docker,
                "exec",
                container,
                "sh",
                "-c",
                'kill -USR1 "$(cat /work/controls/coordinator.pid)"',
            ],
            check=True,
            capture_output=True,
        )
        stopped = wait_for(lambda: phase(dict(A="completed", B="interrupted")))
        assert stopped["resume_available"] and stopped["result"] is None
        wait_for(lambda: not core._PIPELINES[root, name].is_alive())
        dispatch("POST", "/api/resume", name=name, dry_run=False, confirm=True)
        (run_root / "controls/release-B").touch()
        completed = wait_for(lambda: phase(dict(A="completed", B="completed")))
        wait_for(lambda: core.read_jobs(root)["jobs"][name]["status"] == "completed")
        completed = detail()
        assert completed["result"]["reason"] == "attempt_limit"
        assert call_result("A") == first_a
        invocations = [
            path.read_text(encoding="utf-8") for path in (run_root / "controls").glob("invocation-*")
        ]
        assert invocations.count("A") == 1 and invocations.count("B") == 2
        report = subprocess.run(
            [
                sys.executable,
                "-m",
                "corsi",
                "report",
                "--output",
                str(run_root / "run"),
                "--format",
                "json",
            ],
            capture_output=True,
            text=True,
        )
        assert report.returncode == 0, report.stderr
        report = json.loads(report.stdout)
        assert completed["usage"]["known_tokens"] == report["usage"]["known_tokens"] == 75
        assert completed["usage"]["incomplete_usage"] == report["usage"]["incomplete_usage"]
        assert detail()["usage"] == completed["usage"]
        assert len([c for c in completed["calls"] if c["call_id"] == "A"]) == 1
    finally:
        if subprocess.run([docker, "inspect", container], capture_output=True).returncode == 0:
            core.stop_run(root, name)
            wait_for(lambda: core.read_jobs(root)["jobs"][name]["status"] == "stopped")
