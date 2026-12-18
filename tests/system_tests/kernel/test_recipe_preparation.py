# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Recipe configuration, assembly and persistent execution contracts."""

import hashlib
import json
import os
import subprocess
import sys
import time

import pytest
import yaml

from corsi.kernel import assembly
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.execution.supervisor import decode
from corsi.kernel.state.journal import Journal
from tests.support.recipe import journal, resolve

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("local_component_checks")
def test_swebench_first_prepare_after_resume_uses_frozen_workspace(recipe_config, tmp_path, monkeypatch):
    from adapters.benchmarks.swebench.benchmark import EXECUTION
    from corsi.adapters.benchmarks.pinned_data import digest, encode
    from corsi.run.run_format import open_preflighted_run

    row = dict(
        instance_id="fixture__repo-1", base_commit="a" * 40, repo="fixture/repo", problem_statement="Repair formatting"
    )
    artifact = {"key": "b" * 64, "sha256": "c" * 64}
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            [
                dict(split="test", instance=row, workspace_artifact=artifact),
            ]
        ),
        encoding="utf-8",
    )
    recipe_config["orchestrator"] = dict(use="evaluation", operators={})
    recipe_config["target"]["adapter"] = dict(
        module="corsi.adapters.targets.local",
        name="LocalTarget",
        config=dict(
            backend="jiuwenswarm",
            container_image="fixture:jiuwen",
            model_only_network=True,
            trusted_model_gateway=True,
        ),
    )
    recipe_config["worker"] = None
    recipe_config["loop"]["max_attempts"] = 0
    recipe_config["evaluation"].update(
        primary_metric="resolved",
        benchmark=dict(use="swebench", config={"manifest": "manifest.json"}),
    )
    current = resolve(recipe_config, tmp_path)
    frozen_benchmark = current.config["evaluation"]["benchmark"]
    directory = tmp_path / "run"
    original_invoke = assembly._invoke

    def interrupt(records, executor, key, *args, **kwargs):
        if key == "recipe:benchmark":
            raise InterruptedError("Benchmark has not been dispatched")
        return original_invoke(records, executor, key, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(assembly, "_invoke", interrupt)
        with pytest.raises(InterruptedError, match="Benchmark has not been dispatched"):
            with open_preflighted_run(directory, checked_recipe=current, resume=False):
                pytest.fail("Reached Benchmark preparation before interruption")

    identity_file = directory / assembly.recipe_identity_path()
    saved_identity = identity_file.read_bytes()
    run_id = json.loads(saved_identity)["run_id"]
    records = journal(directory, run_id)
    assert records.get("recipe:root") is not None
    assert records.get("recipe:benchmark:execution:0") is None

    with open_preflighted_run(directory, checked_recipe=current, resume=True):
        records = journal(directory, run_id)
        args = records.get("recipe:benchmark:execution:0")["args"]
        assert args[0] == frozen_benchmark
        prepared = records.get("recipe:benchmark")
        assert prepared["conditions"]["execution"] == EXECUTION
        (task,) = prepared["tasks"]
        workspace = dict(base_commit=row["base_commit"], artifact=artifact)
        assert task["public_input"] == {"prompt": row["problem_statement"]}
        assert task["execution_input"] == {"workspace": workspace}
        assert task["content_id"] == digest(
            encode(dict(prompt=row["problem_statement"], repo=row["repo"], workspace=workspace))
        )
        assert prepared["conditions"]["runtime_id"] == digest(
            encode(
                [
                    prepared["conditions"]["grader_id"],
                    prepared["private_artifacts"][0]["sha256"],
                    [task],
                ]
            )
        )
    assert identity_file.read_bytes() == saved_identity


@pytest.mark.usefixtures("local_component_checks")
def test_complete_results_survive_commit_interruptions(recipe_config, tmp_path, monkeypatch):
    recipe = resolve(recipe_config, tmp_path)
    directory = tmp_path / "run"
    original_put = Journal.put
    execute = assembly.ProcessExecutor.execute
    dispatched = []

    def record_dispatch(executor, execution_id, operator, method, *args, **kwargs):
        if operator["module"] == assembly.__name__ and operator["name"] == "PreparationCall":
            assert method not in {previous for _, previous in dispatched}, (
                f"Redispatched {method} after its receipt was saved: {execution_id}"
            )
            dispatched.append((execution_id, method))
        return execute(executor, execution_id, operator, method, *args, **kwargs)

    monkeypatch.setattr(assembly.ProcessExecutor, "execute", record_dispatch)

    def interrupt_before_commit(open_run, key):
        def interrupt(records, current, value):
            if current == key:
                raise InterruptedError(key)
            return original_put(records, current, value)

        with monkeypatch.context() as patch:
            patch.setattr(Journal, "put", interrupt)
            with pytest.raises(InterruptedError, match=f"^{key}$"):
                with open_run:
                    pytest.fail(f"{key} reached the prepared run")

    interrupt_before_commit(create_run(recipe, run_dir=directory), "recipe:identity")
    identity_file = directory / assembly.recipe_identity_path()
    identity = json.loads(identity_file.read_bytes())
    run_id = identity["run_id"]
    records = journal(directory, run_id)
    assert records.archive.get("runtime:recipe:identity") is None
    # Historical identity fields still need to survive reconciliation from the standalone file.
    identity["orchestrator_implementation"] = {"sha256": "0" * 64}
    for binding in identity["implementations"].values():
        binding["source_sha256"] = "1" * 64
    identity_file.write_text(json.dumps(identity))
    saved_identity = identity_file.read_bytes()

    def completed_execution(key, method):
        records = journal(directory, run_id)
        assert records.get(key) is None
        assert records.archive.get(f"runtime:{key}") is None
        execution_id = f"{run_id}:{key}:0"
        assert records.get(f"{key}:execution:0") is not None
        receipt = records.get(f"{key}:result:0")
        assert receipt["status"] == "completed"
        assert receipt["execution_id"] == execution_id
        execution = directory / "executions" / hashlib.sha256(execution_id.encode()).hexdigest()
        request = json.loads((execution / "request.json").read_bytes())
        assert request["method"] == method and request["execution_id"] == execution_id
        finished = json.loads((execution / "finished.json").read_bytes())
        assert finished["execution_id"] == execution_id
        assert finished["termination"]["confirmed"]
        assert json.loads((execution / "result.json").read_bytes())["value"] == receipt["value"]
        return decode(receipt["value"])

    interrupt_before_commit(resume_run(directory), "recipe:root")
    assert journal(directory, run_id).archive.get("reconciled:recipe:identity")
    root = completed_execution("recipe:root", "capture")
    assert root == {"root_id": identity["expected_root"]}
    preparation_log = tmp_path / "prepare.log"
    assert not preparation_log.exists()
    (tmp_path / "seed/solver.py").unlink()

    interrupt_before_commit(resume_run(directory), "recipe:benchmark")
    records = journal(directory, run_id)
    assert records.get("recipe:root") == root
    assert records.archive.get("runtime:recipe:root") is not None
    benchmark = completed_execution("recipe:benchmark", "prepare")
    saved_log = preparation_log.read_bytes()
    assert saved_log.splitlines() == [f"{run_id}:recipe:benchmark:0".encode()]

    interrupt_before_commit(resume_run(directory), "recipe:prepared")
    records = journal(directory, run_id)
    assert records.get("recipe:benchmark") == benchmark
    assert records.archive.get("runtime:recipe:benchmark") is not None
    assert records.archive.get("runtime:recipe:prepared") is None

    with resume_run(directory) as run:
        records = journal(run.directory, run.run_id)
        assert run.run_id == run_id
        assert run.root_id == root["root_id"]
        assert records.get("recipe:prepared")["root_id"] == run.root_id

    assert identity_file.read_bytes() == saved_identity
    assert preparation_log.read_bytes() == saved_log
    assert dispatched == [
        (f"{run_id}:recipe:root:0", "capture"),
        (f"{run_id}:recipe:benchmark:0", "prepare"),
    ]
    requests = [
        json.loads(path.read_bytes())["execution_id"] for path in (directory / "executions").glob("*/request.json")
    ]
    assert sorted(requests) == [f"{run_id}:recipe:benchmark:0", f"{run_id}:recipe:root:0"]


def test_real_interruption_during_preparation(recipe_config, tmp_path):
    recipe_config["evaluation"]["benchmark"]["config"]["delay"] = 60
    recipe_path = tmp_path / "recipe.yaml"
    recipe_path.write_text(yaml.safe_dump(recipe_config))
    directory = tmp_path / "run"
    preparation_log = tmp_path / "prepare.log"
    code = (
        "from corsi.kernel.recipe import load_recipe\nfrom corsi.kernel.assembly import "
        "create_run\nimport sys\nwith create_run(load_recipe(sys.argv[1]),run_dir=sys.argv[2]): pass"
    )
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path))
    process = subprocess.Popen([sys.executable, "-c", code, str(recipe_path), str(directory)], env=env)
    try:
        until = time.monotonic() + 45
        while not preparation_log.exists() and time.monotonic() < until:
            assert process.poll() is None, f"Preparation exited before Benchmark dispatch: {process.returncode}"
            time.sleep(0.05)
        assert preparation_log.exists(), "Timed out waiting for Benchmark preparation to start"
        process.kill()
        process.wait(timeout=10)
        from corsi.kernel.execution.supervisor import ExecutionUncertain

        executor = assembly.ProcessExecutor(directory / "executions")
        until = time.monotonic() + 10
        while True:
            try:
                executor.reconcile()
                break
            except ExecutionUncertain:
                if time.monotonic() >= until:
                    raise
                time.sleep(0.05)
        with resume_run(directory) as run:
            assert journal(directory, run.run_id).get("recipe:prepared")
        attempts = preparation_log.read_text().splitlines()
        assert len(attempts) == 2
        assert attempts[0].endswith(":0") and attempts[1].endswith(":1")
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)


@pytest.mark.usefixtures("local_component_checks")
def test_resume_rejects_invalid_format_without_editing_identity(recipe_config, tmp_path):
    from corsi.run.run_format import FORMAT_FILE

    recipe = resolve(recipe_config, tmp_path)
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        run_id = run.run_id
    marker = directory / FORMAT_FILE
    format_bytes = marker.read_bytes()
    identity = directory / assembly.recipe_identity_path()
    before = identity.read_bytes()
    archive = directory / "archive.jsonl"
    archive_before = archive.read_bytes()
    preparation = (tmp_path / "prepare.log").read_bytes()
    for field, actual in (("record_format", "unknown"), ("schema_version", 999)):
        data = json.loads(format_bytes)
        data[field] = actual
        marker.write_text(json.dumps(data))
        with pytest.raises(assembly.RunConflict, match=rf"run-format.json.{field}: expected .* got {actual!r}"):
            with resume_run(directory):
                pytest.fail(f"Invalid {field} reached the scheduler")
        assert identity.read_bytes() == before
        assert archive.read_bytes() == archive_before
        assert (tmp_path / "prepare.log").read_bytes() == preparation

    marker.write_bytes(format_bytes)
    with resume_run(directory) as run:
        assert run.run_id == run_id
    assert (tmp_path / "prepare.log").read_bytes() == preparation
