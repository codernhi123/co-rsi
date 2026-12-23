# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise Artifact through the plugin API and the real Recipe subprocess."""

import importlib.util
import shutil
import subprocess
import time
from pathlib import Path
from zipfile import ZipFile

import pytest
import yaml

from tests.support.paths import PROJECT
from tests.support.recipe import offline_recipe

pytestmark = pytest.mark.live_env

TEST_IMAGE = "corsi-artifact-runtime:local"


@pytest.fixture
def artifact_api():
    script = PROJECT / "plugins/rsi-lab/tools/rsi_lab_api.py"
    spec = importlib.util.spec_from_file_location("artifact_api_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("paper", [False, True], ids=["solver", "paper"])
def test_artifact_recipe_runs_and_exports(artifact_api, tmp_path, paper):
    executable = shutil.which("docker")
    if executable is None:
        pytest.skip("Requires Docker")
    docker = str(Path(executable).absolute())
    if subprocess.run([docker, "image", "inspect", TEST_IMAGE], capture_output=True).returncode:
        pytest.skip("Requires the local RSI Lab artifact runtime image")
    runtime = tmp_path / "runtime"
    for folder in ("corsi", "tests"):
        shutil.copytree(PROJECT / folder, runtime / folder, ignore=shutil.ignore_patterns("__pycache__"))
    scenario = "paper" if paper else "solver"
    scenario_dir = runtime / "examples" / scenario
    scenario_dir.mkdir(parents=True)
    paths = ["target.source"]
    if not paper:
        recipe = offline_recipe()
        recipe["evaluation"]["benchmark"]["config"]["log"] = "/work/prepare.log"
        asset = "solver.py"
        seed = scenario_dir / "seed"
        seed.mkdir()
        (seed / asset).write_bytes(b"def solve():\n    return 1\n")
        expected = b"def solve():\n    return 1  # optimized\n"
    else:
        paper_scenario = PROJECT / "examples/paper_refinement"
        shutil.copytree(
            paper_scenario,
            runtime / "examples/paper_refinement",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        shutil.copytree(paper_scenario / "seed", scenario_dir / "seed")
        main = scenario_dir / "seed" / "main.tex"
        lines = main.read_text(encoding="utf-8").splitlines()
        main.write_text(
            "\n".join(line for line in lines if not line.startswith("\\input{") or "sections/conclusion" in line)
            + "\n",
            encoding="utf-8",
        )
        recipe = yaml.safe_load((paper_scenario / "recipe.yaml").read_text(encoding="utf-8"))
        recipe["worker"] = {
            "client": {"module": "tests.system_tests.examples.paper_refinement.paper_worker", "name": "PaperWorker"},
            "provider": "test",
            "model_name": "offline",
        }
        recipe["evaluation"]["benchmark"]["config"].update(fake_judge={}, l1_samples=2, judge_backoff_s=0)
        recipe["orchestrator"]["operators"]["filter"]["config"]["parameters"]["compile_latex"] = False
        paths.append("evaluation.benchmark.config.paper")
        asset = "refs.bib"
        expected = (scenario_dir / "seed" / asset).read_bytes()
    (scenario_dir / "recipe.yaml").write_text(yaml.safe_dump(recipe, allow_unicode=True), encoding="utf-8")
    (scenario_dir / "rsi-lab-artifact.yaml").write_text(
        yaml.safe_dump(
            {
                "title": scenario,
                "relative_paths": paths,
                "runtime_image": TEST_IMAGE,
            }
        ),
        encoding="utf-8",
    )
    relative_manifest = (scenario_dir / "rsi-lab-artifact.yaml").relative_to(runtime)
    catalog_path = runtime / "corsi/application/catalog/catalog.yaml"
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    catalog_path.write_text(
        yaml.safe_dump({"configurations": {}, "artifacts": {scenario: relative_manifest.as_posix()}}),
        encoding="utf-8",
    )

    def request(method, route, **payload):
        return artifact_api.dispatch(method, route, body=payload, default_root=str(runtime))

    assert request("GET", "/api/bootstrap")["experiments"][0]["path"] == f"artifact:{scenario}"
    form = dict(
        base=f"artifact:{scenario}",
        name="artifact-test",
        optimization_object="artifact",
        max_attempts=1,
    )
    edited = "sections/conclusion.tex" if paper else "solver.py"
    form.update(operators={"select": "latest_accepted"}, editable_paths=[edited])
    bad = request("POST", "/api/experiment", **dict(form, base="artifact:../solver"))
    assert bad["code"] == "ARTIFACT_TEMPLATE"
    preview = request("POST", "/api/experiment", **form, action="preview-yaml")
    assert preview["preview"], preview
    assert yaml.safe_load(preview["content"])["loop"]["max_attempts"] == 1
    created = request("POST", "/api/experiment", **form)
    assert created["success"], created
    run = dict(experiment=created["path"], run_name=form["name"])
    assert request("POST", "/api/start", **run, dry_run=False)["code"] == "CONFIRM_REQUIRED"
    dry = request("POST", "/api/start", **run)
    assert [command["step"] for command in dry["commands"]] == ["init", "run"]
    assert not (runtime / "local_runs" / run["run_name"]).exists()

    launch = request("POST", "/api/start", **run, dry_run=False, confirm=True)
    assert launch["success"], launch
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        job = request("GET", "/api/jobs")["jobs"][run["run_name"]]
        if job["status"] != "running":
            break
        time.sleep(0.2)
    logs = "\n".join(
        Path(path).read_text(encoding="utf-8", errors="replace")
        for path in job["logs"].values()
        if Path(path).is_file()
    )
    assert job["status"] == "completed", logs[-6000:]
    effective = yaml.safe_load(
        (runtime / "local_runs" / run["run_name"] / "input" / "recipe.yaml").read_text(encoding="utf-8")
    )
    assert effective["orchestrator"]["operators"]["select"] == {"use": "latest_accepted"}
    scope = effective.get("scope", effective.get("surface"))
    assert scope["editable"] == [edited]

    detail = request("GET", "/api/run", name=run["run_name"])
    assert detail["attempts"] and detail["evaluations"], detail
    assert detail["result"]["selected_version"]
    overview = request("GET", "/api/overview")
    row = next(item for item in overview["board"] if item["name"] == run["run_name"])
    assert row["config"]["scenario_label"] == scenario
    assert row["trend"]["metric"] == recipe["evaluation"]["primary_metric"]
    assert row["score"] is not None
    exported = request("POST", "/api/artifact/export", name=run["run_name"])
    assert exported["success"] and exported["selected_version"] == detail["result"]["selected_version"]
    with ZipFile(exported["path"]) as archive:
        assert archive.read(asset) == expected
    assert [command["step"] for command in request("POST", "/api/start", **run)["commands"]] == ["run"]
