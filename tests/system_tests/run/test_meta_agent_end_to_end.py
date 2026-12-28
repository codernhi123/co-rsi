"""Bad retry configuration -> real diagnostic Worker -> next-round recovery."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from corsi.application import hotfix
from corsi.report import records
from tests.support.liteagent_http import provider
from tests.support.recipe import offline_recipe

pytestmark = pytest.mark.replay_e2e


def cli(*args, stdout=None, **options):
    return subprocess.run(
        [sys.executable, "-m", "corsi", *map(str, args)],
        stdout=stdout,
        stderr=subprocess.STDOUT if stdout else subprocess.PIPE,
        timeout=180,
        **options,
    )


def test_bad_retry_configuration_recovers_through_real_monitor(tmp_path):
    root = Path(os.environ.get("META_E2E_OUTPUT", str(tmp_path)))
    root.mkdir(parents=True, exist_ok=True)
    seed = root / "seed"
    seed.mkdir()
    (seed / "solver.py").write_text("def solve():\n    return 1\n")
    workspace = root / "monitor"
    config = offline_recipe()
    config["target"]["source"] = str(seed)
    config["target"]["adapter"] = dict(module="tests.support.meta_agent_e2e", name="ScoreTarget")
    config["orchestrator"]["operators"]["optimize"] = dict(
        module="tests.support.meta_agent_e2e",
        name="RetryOptimize",
        config=dict(state_dir=str(root / "main-faults"), delay=0, wait_dir=str(workspace), wait_timeout=60),
    )
    # Allow one in-flight round while diagnosis queues the revision, then two observation rounds.
    config["loop"].update(max_attempts=5, max_retries=0, stage_timeout=120, total_timeout=720)
    config["evaluation"]["benchmark"]["config"]["log"] = str(root / "prepare.log")
    recipe = root / "recipe.yaml"
    recipe.write_text(yaml.safe_dump(config))
    with (root / "doctor.log").open("w") as log:
        assert cli("doctor", "--recipe", recipe, "--components", "--format", "json", stdout=log).returncode == 0
    run = root / "run"
    with (root / "prepare-cli.log").open("w") as log:
        assert cli("prepare", "--recipe", recipe, "--output", run, stdout=log).returncode == 0

    def repair(reply):
        reply["choices"][0]["message"]["content"] = json.dumps(
            dict(
                hypothesis="A retry-safe transient optimizer call is failing with retries disabled",
                expected_effect="Allow one retry so subsequent rounds can finish optimization and validation",
                patch=dict(loop=dict(max_retries=1)),
            )
        )

    with provider(transform=repair) as (model, calls):
        env = dict(os.environ, META_E2E_KEY=model["api_key"])
        meta = dict(
            metric="score",
            direction="maximize",
            interval=0.2,
            stall_seconds=180,
            plateau_rounds=5,
            observe_rounds=2,
            queued_seconds=120,
            allow={"loop.max_retries": dict(group="retry", min=0, max=1, step=1)},
            diagnosis=dict(
                timeout=model.get("diagnosis_timeout", 60),
                token_limit=4096,
                worker=dict(
                    provider="openai",
                    model_name=model["model_name"],
                    client=dict(
                        module="corsi.substrate.metering.model_client",
                        name="AgentCoreClient",
                        config=dict(
                            model=model["model_name"],
                            client_provider="OpenAI",
                            api_base=model["base_url"],
                            api_key_env="META_E2E_KEY",
                            timeout=model.get("timeout", 15),
                            max_tokens=model.get("output_limit", 512),
                        ),
                    ),
                ),
            ),
        )
        meta_path = root / "meta.yaml"
        meta_path.write_text(yaml.safe_dump(meta))
        with (root / "monitor-cli.log").open("w") as monitor_log, (root / "run-cli.log").open("w") as run_log:
            monitor = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "corsi",
                    "meta-agent",
                    "monitor",
                    "--output",
                    str(run),
                    "--workspace",
                    str(workspace),
                    "--config",
                    str(meta_path),
                ],
                stdout=monitor_log,
                stderr=subprocess.STDOUT,
                env=env,
            )
            experiment = None
            try:
                deadline = time.monotonic() + 60
                while not list(workspace.glob("event-*.json")):
                    assert monitor.poll() is None, (root / "monitor-cli.log").read_text()
                    assert time.monotonic() < deadline
                    time.sleep(0.1)
                experiment = subprocess.Popen(
                    [sys.executable, "-m", "corsi", "run", "--output", str(run), "--resume"],
                    stdout=run_log,
                    stderr=subprocess.STDOUT,
                )
                deadline = time.monotonic() + 600
                while True:
                    events = [json.loads(p.read_bytes()) for p in sorted(workspace.glob("event-*.json"))]
                    if any(e["kind"] == "improved" for e in events):
                        break
                    assert monitor.poll() is None, (root / "monitor-cli.log").read_text()
                    assert time.monotonic() < deadline, [e["kind"] for e in events][-20:]
                    if experiment.poll() not in (None, 0):
                        raise AssertionError(
                            dict(experiment_exit=experiment.returncode, events=[e["kind"] for e in events][-20:])
                        )
                    if experiment.returncode == 0:
                        # Give the monitor a final poll of the committed archive.
                        deadline = min(deadline, time.monotonic() + 15)
                    time.sleep(0.2)
                monitor.send_signal(signal.SIGINT)
                monitor.wait(timeout=20)
                assert experiment.wait(timeout=180) == 0, (root / "run-cli.log").read_text()
            finally:
                for process in (monitor, experiment):
                    if process is not None and process.poll() is None:
                        process.send_signal(signal.SIGINT)
                        process.wait(timeout=30)
        events = [json.loads(p.read_bytes()) for p in sorted(workspace.glob("event-*.json"))]
        status = hotfix.inspect(run)
        view = records.summary(run)
        assert len(status["revisions"]) == 1
        assert status["revisions"][0]["changes"]["loop"]["max_retries"] == 1
        assert any(1 in r["revisions"] for r in status["rounds"])
        assert len(calls) == 1
        evidence = json.loads(calls[0]["messages"][-1]["content"])
        assert evidence["current_parameters"]["loop.max_retries"] == 0
        assert evidence["trigger"] == "exception" and evidence["failures"]
        assert any("Injected recoverable optimizer" in str(row.get("reason")) for row in evidence["failures"])
        assert {"diagnosing", "proposal", "intent", "queued", "applied", "observing", "improved"} <= {
            e["kind"] for e in events
        }
        attempts = list(view["attempts"].values())
        assert any(a["status"] == "failed" for a in attempts)
        assert any(a["status"] == "promoted" for a in attempts)
        summary = dict(
            model=model.get("evidence_kind", "local_http_fixture"),
            model_name=model["model_name"],
            diagnosis_calls=len(calls),
            initial_parameters=evidence["current_parameters"],
            failure_evidence=evidence["failures"],
            changes=status["revisions"][0]["changes"],
            attempts=[dict(attempt_id=k, status=v["status"]) for k, v in view["attempts"].items()],
            monitor_events=[e["kind"] for e in events],
            outcome=next(e["data"] for e in events if e["kind"] == "improved"),
        )
        (root / "e2e-result.json").write_text(json.dumps(summary, indent=2))
