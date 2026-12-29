"""The real archive and Docker checks are independently opt-in. Neither needs a model."""

import json
import os
from collections import Counter
from pathlib import Path

import pytest
import yaml

from corsi.adapters.benchmark.polyglot import data, scoring
from corsi.adapters.benchmark.polyglot.benchmark import PolyglotBenchmark
from corsi.adapters.benchmark.registration import registration
from corsi.application.experiment import plan_experiment, prepare_experiment
from corsi.contracts.benchmark import Task
from corsi.substrate.preparation import PreparationContext, ScoringContext

CONFIG = Path(__file__).resolve().parents[5] / "examples/polyglot/jiuwenswarm-skill.yaml"
SKILL = "skills/strict_output/SKILL.md"


@pytest.mark.replay_e2e
def test_polyglot_registered_experiment(tmp_path):
    entry = registration("polyglot")
    assert entry.dataset_provider() is data.DATASET
    assert entry.task_kind == "text"
    plan = plan_experiment(CONFIG, tmp_path / "output", operation="prepare")
    recipe = plan["recipe"]
    assert recipe["scope"]["editable"] == [SKILL]
    assert recipe["loop"]["max_attempts"] == 2
    assert recipe["evaluation"]["repetitions"] == 1
    assert recipe["evaluation"]["recovery"]["max_retries"] == 0
    assert plan["profile"]["dataset_plan"]["options"]["counts"] == data.COUNTS
    assert plan["recipe"]["orchestrator"]["operators"]["rollout"]["config"] == {
        "batch_size": 10,
        "num_epochs": 2,
        "seed": 42,
    }


@pytest.mark.live_env
def test_polyglot_real_cache(tmp_path, monkeypatch):
    cache = os.environ.get("CORSI_POLYGLOT_CACHE")
    if not cache:
        pytest.skip("Set CORSI_POLYGLOT_CACHE for real pinned data, always offline")
    monkeypatch.setenv("MODEL_NAME", "offline")
    monkeypatch.setenv("WORKER_MODEL_NAME", "offline")

    # This checks the real archive and scope only. Docker has separate opt-in tests.
    async def offline_image(timeout):
        return "sha256:" + "a" * 64

    if os.environ.get("CORSI_POLYGLOT_MULTILINGUAL") != "1":
        monkeypatch.setattr(scoring, "_toolchain_id", offline_image)
    dest = tmp_path / "input"
    recipe_path = prepare_experiment(CONFIG, dest, dataset_cache=Path(cache), offline=True)
    recipe = yaml.safe_load(recipe_path.read_bytes())
    assert recipe["scope"]["editable"] == [SKILL]
    assert sorted(p.relative_to(dest / "source").as_posix() for p in (dest / "source").rglob("SKILL.md")) == [SKILL]
    agent = yaml.safe_load((dest / "source/agent.yaml").read_bytes())
    assert agent["skills"] == ["strict_output"] and agent["tools"] == ["read_file"]
    config = PolyglotBenchmark.resolve_config(recipe["evaluation"]["benchmark"]["config"], base_dir=dest)
    prepared = PolyglotBenchmark.prepare(config, PreparationContext(tmp_path, "run", "setup", None))
    tasks = [Task(**item) for item in prepared["tasks"]]
    assert Counter(task.split for task in tasks) == data.COUNTS
    assert len({task.content_id for task in tasks}) == len({task.task_id for task in tasks}) == 225
    assert Counter(task.task_id.split("__")[0] for task in tasks) == {
        "python": 34,
        "go": 39,
        "java": 47,
        "javascript": 49,
        "rust": 30,
        "cpp": 26,
    }
    assert [task.split for task in tasks if task.task_id == "python__dominoes"] == ["train"]
    assert not prepared["public_artifacts"] and len(prepared["private_artifacts"]) == 226
    context = ScoringContext(prepared, config, directory=tmp_path, run_id="run", root_id="run")
    grader = PolyglotBenchmark.create(prepared, context)
    for task in tasks:
        assert task.execution_input is None
        fixture = json.loads(context.read_artifact(grader.fixtures[task.task_id]))
        assert not set(fixture["outputs"]) & fixture["files"].keys()
        assert all(fixture["files"][p] not in task.public_input["prompt"] for p in fixture["tests"])
        assert all(data.safe_path(p) for p in [*fixture["files"], *fixture["outputs"]])
        assert fixture["tests"]
    manifest = Path(config["manifest"])
    changed = json.loads(manifest.read_bytes())
    changed["members"]["val"][0] = changed["members"]["train"][0]
    manifest.write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="manifest changed"):
        data.verified_exercises(manifest)


@pytest.mark.live_env
@pytest.mark.skipif(os.environ.get("CORSI_POLYGLOT_DOCKER") != "1", reason="Explicit Docker opt-in required")
@pytest.mark.parametrize(
    ("body", "outcome"),
    [
        ("def square(x): return x * x", "passed"),
        ("print(42)\ndef square(x): return x * x", "passed"),
        ("print(42, flush=True)\ndef square(x): return x * x", "passed"),
        ("import atexit\natexit.register(print, 42)\ndef square(x): return x * x", "passed"),
        ("def square(x): return -1", "failed"),
        ("def square(:", "failed"),
        ("import time\ndef square(x): time.sleep(30)", "timed_out"),
        ("print('passed', flush=True)\nraise SystemExit(0)", "failed"),
    ],
)
def test_polyglot_python_docker(body, outcome):
    fixture = dict(
        language="python",
        outputs=["square.py"],
        tests=["square_test.py"],
        files={
            "square_test.py": (
                "import unittest\nfrom square import square\n"
                "class SquareTest(unittest.TestCase):\n"
                "    def test_result(self): self.assertEqual(square(3), 9)\n"
            )
        },
    )
    timeout = 13 if outcome == "timed_out" else 45
    assert scoring.run_tests(fixture, {"square.py": body}, timeout=timeout) == outcome


# Every positive and negative submission goes through the production grading transport.
CONTROLS = dict(
    python=(
        "adder.py",
        "def add(a,b): return a+b\n",
        "adder_test.py",
        "import unittest,adder\nclass Cases(unittest.TestCase):\n"
        " def test_add(self): self.assertEqual(adder.add(2,3),5)\n",
        {},
    ),
    cpp=(
        "adder.cpp",
        "int add(int a,int b){return a+b;}\n",
        "adder_test.cpp",
        '#include "test/catch.hpp"\nint add(int,int);\nTEST_CASE("example") { REQUIRE(add(2,3)==5); }\n',
        {},
    ),
    go=(
        "adder.go",
        "package adder\nfunc Add(a,b int) int {return a+b}\n",
        "adder_test.go",
        'package adder\nimport "testing"\nfunc TestAdd(t *testing.T) { if Add(2,3)!=5 { t.Fatal("wrong") } }\n',
        {"go.mod": "module example.org/adder\n\ngo 1.19\n"},
    ),
    java=(
        "src/main/java/Adder.java",
        "public class Adder {public static int add(int a, int b){return a+b;}}",
        "src/test/java/AdderTest.java",
        "import org.junit.jupiter.api.Test;import org.junit.jupiter.api.Disabled;"
        "import static org.junit.jupiter.api.Assertions.*;\n"
        "public class AdderTest {\n@Disabled\n@Test void check(){assertEquals(5,Adder.add(2,3));}}\n",
        {},
    ),
    javascript=(
        "adder.js",
        "export function add(a,b){return a+b;}",
        "adder.spec.js",
        'import {add} from "./adder"; test.skip("sum",()=>expect(add(2,3)).toBe(5));',
        {},
    ),
    rust=(
        "src/lib.rs",
        "pub fn add(a:i32,b:i32)->i32{a+b}",
        "tests/check.rs",
        "#[test] #[ignore] fn example(){assert_eq!(adder::add(2,3),5);}",
        {"Cargo.toml": '[package]\nname="adder"\nversion="0.1.0"\nedition="2021"\n'},
    ),
)


@pytest.mark.live_env
@pytest.mark.skipif(os.environ.get("CORSI_POLYGLOT_MULTILINGUAL") != "1", reason="Requires local six-language images")
@pytest.mark.parametrize("language", sorted(CONTROLS))
def test_language_controls(language, monkeypatch):
    path, implementation, suite, tests, support = CONTROLS[language]
    files = {suite: tests, **support}
    if language == "cpp":
        # Reuse only the two pinned Catch framework files from a training exercise.
        raw = data.sources(Path(os.environ["CORSI_POLYGLOT_CACHE"]), offline=True)
        manifest, exercises, _ = data.build(raw, counts=data.COUNTS, seed=42)
        key = next(k for k in manifest["members"]["train"] if k.startswith("cpp__"))
        _, item = data.exercise(key, exercises[key])
        for name in ("test/catch.hpp", "test/tests-main.cpp"):
            files[name] = item["files"][name]
    fixture = dict(language=language, outputs=[path], files=files, tests=[suite])
    monkeypatch.setenv("CORSI_EXECUTION_ID", f"control-{language}-inspect")
    pin = scoring.runtime(multilingual=True)["toolchain"]
    for expected, source in (  # test-lint: allow-loop (positive and negative controls reuse prepared fixture and toolchain pin)
        ("passed", implementation),
        ("failed", implementation.replace("a+b", "a-b")),
    ):
        monkeypatch.setenv("CORSI_EXECUTION_ID", f"control-{language}-{expected}")
        assert scoring.run_tests(fixture, {path: source}, timeout=120, toolchain=pin) == expected
