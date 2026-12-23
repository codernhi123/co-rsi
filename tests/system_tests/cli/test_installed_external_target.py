# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Installed CLI, a caller-owned Target module, and actual Broker/Docker tasks."""

import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
import yaml

from corsi.adapters.shared.experiment_broker import ExperimentBroker
from corsi.kernel.dispatch.worker import decode
from corsi.substrate.leasing import SqliteLedger
from corsi.substrate.sandbox.docker_api import DockerAPI
from corsi.substrate.sandbox.local_broker import LABEL
from tests.support.container_resources import address, assert_removed
from tests.support.liteagent_http import provider
from tests.support.paths import PROJECT
from tests.support.recipe import make_config
from tests.support.sandbox_broker import SECRET, service

pytestmark = [
    pytest.mark.skipif(
    not os.environ.get("CORSI_INSTALLED_PYTHON") or not os.environ.get("CORSI_TASK_IMAGE"),
    reason="Requires an installed CO-RSI Python and a Docker Task image",
),
    pytest.mark.live_env,
]


@pytest.fixture
def installed(tmp_path):
    app = tmp_path / "application"
    app.mkdir()
    for name in ("external_broker_target.py", "external_broker_search.py"):
        shutil.copyfile(PROJECT / "tests" / "fixtures" / name, app / name)
    image = os.environ["CORSI_TASK_IMAGE"]
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "PYTHONPATH",
            "PYTHONHOME",
            "CORSI_BROKER_URL",
            "CORSI_BROKER_SECRET_FILE",
        }
    }
    python = os.environ["CORSI_INSTALLED_PYTHON"]

    def run(*args):
        return subprocess.run(
            [python, *map(str, args)],
            cwd=app,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    origin = run("-c", "import corsi, external_broker_target as t; print(corsi.__file__); print(t.__file__)")
    assert origin.returncode == 0, origin.stderr
    platform, target = map(Path, origin.stdout.splitlines())
    assert "site-packages" in platform.parts and not platform.is_relative_to(PROJECT)
    assert target == app / "external_broker_target.py"
    config = make_config(app)
    config.pop("worker")
    config["target"]["adapter"] = dict(
        module="external_broker_target",
        name="Target",
        config={"image": image},
    )
    config["evaluation"].update(benchmark=dict(module="external_broker_target", name="Benchmark"))
    config["evaluation"].update(repetitions=2, execution_timeout=45)
    config["evaluation"]["recovery"]["max_retries"] = 0

    def setup(name, *, facility=False, search=False):
        config["evaluation"]["benchmark"]["config"] = {"facility": facility}
        if search:
            config["orchestrator"]["operators"]["optimize"] = dict(
                module="external_broker_target",
                name="BranchOptimize",
            )
            config["evaluation"]["repetitions"] = 1
            config["loop"]["scheduling"] = dict(quotas=dict(search=dict(frontier=2), compute=dict(slots=3)))
        else:
            config["orchestrator"] = dict(use="evaluation", config={}, operators={})
            config["loop"]["max_attempts"] = 0
        recipe = app / f"{name}.yaml"
        recipe.write_text(yaml.safe_dump(config))
        return recipe, tmp_path / name

    def cli(*args, output):
        return run("-m", "corsi", *args, "--output", output, "--offline", "--format", "json")

    return setup, cli, run, env, image


def parsed(response):
    assert response.returncode == 0, response.stderr + response.stdout
    return json.loads(response.stdout)


def archived_events(output):
    return [json.loads(line)["event"] for line in (output / "archive.jsonl").read_text().splitlines()]


def usage_facts(output):
    return [
        json.loads((output / reference["path"]).read_text())
        for event in archived_events(output)
        if event["kind"] == "usage_recorded"
        for reference in event["artifacts"]
    ]


def committed_evaluation(output, key):
    (event,) = [
        row
        for row in archived_events(output)
        if row.get("evaluation_id") == key and row["kind"] == "evaluation_recorded"
    ]
    return json.loads((output / event["metadata"]["report_path"]).read_text())["report"]


def target_usage(output):
    return [fact for fact in usage_facts(output) if fact["context"]["purpose"] == "target_usage"]


def assert_usage(output, physical_calls):
    facts = target_usage(output)
    assert len(facts) == len({row["call_id"] for row in facts}) == physical_calls
    assert sum(row["usage"]["known_tokens"] for row in facts) == 6 * physical_calls
    return facts


def set_external(env, origin, url, secret):
    env.update(
        MODEL_NAME=origin["model_name"],
        CORSI_BROKER_URL=url,
        CORSI_BROKER_SECRET_FILE=str(secret),
    )


def broker_for(tmp_path, origin, image):
    gateway = dict(llm=address(origin), max_calls=3, timeout=10)
    return ExperimentBroker(tmp_path / "broker", SECRET, {"external-fixture": gateway}, [image])


def assess_four(cli, output, root):
    args = ("evaluate", "--snapshot", root, "--split", "val", "--evaluation-id", "external-val")
    evaluation = parsed(cli(*args, output=output))
    assert evaluation["complete"]
    assert {(item["task_id"], item["repetition"], item["scores"]["score"]) for item in evaluation["items"]} == {
        ("val-a", 0, 1),
        ("val-a", 1, 1),
        ("val-b", 0, 1),
        ("val-b", 1, 0),
    }
    assert evaluation["metrics"] == {"score": 0.75}
    for item in evaluation["items"]:
        execute, grade = item["calls"]
        assert item["status"] == "graded" and grade["error"] is None
        assert execute["result"]["execution_artifacts"]["complete"]
        assert execute["result"]["execution_artifacts"]["task_id"] == item["task_id"]
    assert evaluation["items"][-1]["calls"][0]["result"]["status"] == "failed"
    assert evaluation["items"][0]["calls"][0]["result"]["output"]["budget_denied"]
    usage = assert_usage(output, 4)
    assert parsed(cli(*args, output=output)) == evaluation
    assert assert_usage(output, 4) == usage


def test_external_target_installed_cli_preflights_and_records_episodes(installed, tmp_path, monkeypatch):
    setup, cli, run, env, image = installed
    recipe, output = setup("evaluation")
    secret = tmp_path / "secret"
    secret.write_text(SECRET)
    with provider(host="0.0.0.0") as (origin, calls):
        broker = broker_for(tmp_path, origin, image)
        with service(broker) as url:
            set_external(env, origin, url, secret)
            prepared = parsed(cli("prepare", "--recipe", recipe, output=output))
            capabilities = broker.capabilities()
            monkeypatch.setattr(
                broker, "capabilities", lambda: [cap for cap in capabilities if cap != "external_tasks_v1"]
            )
            doctor = run("-m", "corsi", "doctor", "--recipe", recipe, "--components", "--offline", "--format", "json")
            assert doctor.returncode
            (readiness,) = [check for check in json.loads(doctor.stdout)["checks"] if check["id"] == "broker.readiness"]
            assert readiness["status"] == "fail" and "external_tasks_v1" in readiness["remediation"]
            args = ("evaluate", "--snapshot", prepared["root_id"], "--split", "val", "--evaluation-id", "external-val")
            denied = cli(*args, output=output)
            assert denied.returncode != 0 and "external_tasks_v1" in denied.stdout + denied.stderr
            assert not calls and not list(broker.directory.glob("*.json"))
            monkeypatch.setattr(broker, "capabilities", lambda: capabilities)
            admitted = broker.images.pop(image)
            try:
                denied = cli(*args, output=output)
                assert denied.returncode != 0 and "does not admit Task image" in denied.stdout + denied.stderr
                assert not calls and not list(broker.directory.glob("*.json"))
            finally:
                broker.images[image] = admitted
            assess_four(cli, output, prepared["root_id"])
            assert len(calls) == 4

            recipe, output = setup("facility", facility=True)
            prepared = parsed(cli("prepare", "--recipe", recipe, output=output))
            args = ("evaluate", "--snapshot", prepared["root_id"], "--split", "val", "--evaluation-id", "facility-val")
            response = cli(*args, output=output)
            assert response.returncode and "Shared evaluation facility failed" in response.stdout + response.stderr
            report = committed_evaluation(output, "facility-val")
            (error,) = [item for item in report["items"] if item.get("failure_kind") == "facility"]
            assert (error["task_id"], error["repetition"], error["failed_stage"]) == ("val-b", 0, "execute")
            (failed,) = error["calls"]
            assert failed["failure_facts"]["failure_kind"] == "task_exit"
            assert failed["failure_facts"]["execution_artifacts"]["complete"]
            count = len(calls)
            usage = assert_usage(output, count - 4)
            reused = cli(*args, output=output)
            assert reused.returncode and "Shared evaluation facility failed" in reused.stdout + reused.stderr
            assert len(calls) == count and assert_usage(output, count - 4) == usage
        for path in broker.directory.glob("*.json"):
            record = json.loads(path.read_text())
            assert record["cleanup_confirmed"]
            assert_removed(DockerAPI(), record["resources"])


def test_external_target_search_resumes_committed_successor(installed, tmp_path):
    setup, _, run, env, image = installed
    recipe, output = setup("search", search=True)
    secret = tmp_path / "secret"
    secret.write_text(SECRET)
    b_started = threading.Event()

    def order(request):
        body = json.loads(request["messages"][-1]["content"])
        if body["task_id"] == "train-b":
            b_started.set()
        elif not b_started.wait(10):
            raise RuntimeError("B did not start while A was running")

    with provider(host="0.0.0.0", observe_request=order) as (origin, calls):
        broker = broker_for(tmp_path, origin, image)
        with service(broker) as url:
            set_external(env, origin, url, secret)
            args = ("external_broker_search.py", recipe, output)
            interrupted = run(*args, "interrupt")
            assert interrupted.returncode == 82, interrupted.stderr
            assert len(calls) == 2 and b_started.is_set()
            prefix = "search:run:17:broker-acceptance"

            def decisions():
                ledger = SqliteLedger(output / "scheduling.sqlite3")
                try:
                    return ledger.load_decisions(prefix)
                finally:
                    ledger.close()

            (decision,) = decisions()
            assert decision["consumed"] == ["A"] and decision["cancelled"] == ["B"]
            assert [row["key"] for row in decode(decision["successors"])] == ["C"]
            committed = parsed(run(*args, "resume"))
            assert committed["reason"] == "search_done"
            assert len(calls) == 3
            facts = assert_usage(output, 3)
            assert parsed(run(*args, "resume")) == committed
            assert assert_usage(output, 3) == facts and len(calls) == 3
            assert [row["consumed"] for row in decisions()] == [["A"], ["C"]]
            requests = [json.loads(call["messages"][-1]["content"]) for call in calls]
            (a, c) = [item["snapshot_id"] for item in requests if item["task_id"] == "train-a"]
            (b,) = [item["snapshot_id"] for item in requests if item["task_id"] == "train-b"]
            assert a == c and a != b

        records = [json.loads(path.read_text()) for path in broker.directory.glob("*.json")]
        assert sorted(row["task_id"] for row in records) == ["train-a", "train-a", "train-b"]
        for record in records:
            assert record["cleanup_confirmed"]
            assert_removed(DockerAPI(), record["resources"])


@pytest.mark.skipif(
    not os.environ.get("CORSI_B6_FRAMEWORK_REPOSITORY"), reason="Requires a matching local Broker image"
)
def test_external_target_with_automatically_managed_local_broker(installed, tmp_path):
    setup, cli, _, env, image = installed
    recipe, output = setup("local")
    env.update(
        CORSI_RUNTIME_DIR=str(tmp_path / "runtime"),
        CORSI_TRUSTED_TASK_IMAGES=image,
        CORSI_IMAGE_REPOSITORY=os.environ["CORSI_B6_FRAMEWORK_REPOSITORY"],
    )
    with provider(host="0.0.0.0") as (origin, calls):
        model = address(origin)
        env.update(
            MODEL_NAME=model["model_name"],
            OPENAI_API_KEY=model["api_key"],
            OPENAI_BASE_URL=model["base_url"],
        )
        try:
            prepared = parsed(cli("prepare", "--recipe", recipe, output=output))
            assess_four(cli, output, prepared["root_id"])
            assert len(calls) == 4
        finally:
            saved = output / "runtime/local-broker.json"
            if saved.exists():
                identity = json.loads(saved.read_text())["identity"]
                name = "corsi-broker-" + identity[:32]
                engine = DockerAPI()
                broker = engine.json("GET", f"/containers/{name}/json")
                assert broker["Config"]["Labels"][LABEL] == identity
                engine.request("DELETE", f"/containers/{name}?force=1&v=1")
                for mount in broker["Mounts"]:
                    if mount["Destination"] == "/state" and mount["Type"] == "volume":
                        engine.request("DELETE", f"/volumes/{mount['Name']}")
