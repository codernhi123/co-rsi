import subprocess
from pathlib import Path

import pytest

from corsi.adapters.benchmark.ppteval.benchmark import PPTEvalBenchmark, usage_receipt
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe

ROOT = Path(__file__).resolve().parents[4]


def settings():
    return dict(
        source=str(ROOT / ".cache/ppteval-source"),
        python=str(ROOT / ".cache/ppteval-venv/bin/python"),
        task_ids=["3-002"],
        renderer_image="corsi-office-judge:20261210-v3",
        dataset_kind="fixture",
        file_overrides={"3-002": str(ROOT / "local_runs/judge-ppteval-20261210/fixture-original.pptx")},
    )


@pytest.mark.replay_e2e
def test_unknown_usage_not_zero_complete():
    r = usage_receipt([dict(model="m", usage={"prompt_tokens": 10}, complete=False)])
    assert r["usage"]["input_tokens"] == 10 and not r["complete"]
    assert usage_receipt([])["complete"]


@pytest.mark.replay_e2e
def test_fixture_labels_and_venv_path(tmp_path):
    c = settings()
    n = PPTEvalBenchmark.resolve_config(c, base_dir=tmp_path)
    assert n["python"].endswith("/.cache/ppteval-venv/bin/python")
    c["dataset_kind"] = "official"
    with pytest.raises(ValueError):
        PPTEvalBenchmark.resolve_config(c, base_dir=tmp_path)


@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.live_env
def test_official_verifier_formal_report_and_resume(recipe_config, tmp_path):
    if (
        not (ROOT / ".cache/ppteval-venv/bin/python").exists()
        or not (ROOT / ".cache/ppteval-source/SOURCE.json").exists()
    ):
        pytest.skip("Install pinned external PPT-Eval runtime/source first")
    fixtures = tmp_path / "fixtures"
    subprocess.run(
        [
            str(ROOT / ".cache/ppteval-venv/bin/python"),
            "-I",
            str(ROOT / "tests/fixtures/ppteval/make_fixtures.py"),
            str(fixtures),
        ],
        check=True,
    )
    config = settings()
    config["file_overrides"] = {"3-002": str(fixtures / "fixture-original.pptx")}
    v = recipe_config
    v["target"]["adapter"] = dict(module="tests.support.ppteval_target", name="PPTReplayTarget")
    v["target"]["config"] = {"candidate": str(fixtures / "correct/3-002.pptx")}
    # Adapter config is nested in the target adapter binding in the recipe schema.
    v["target"]["adapter"]["config"] = v["target"].pop("config")
    v["evaluation"]["benchmark"] = dict(
        module="corsi.adapters.benchmark.ppteval.benchmark", name="PPTEvalBenchmark", config=config
    )
    v["evaluation"]["primary_metric"] = "official_score"
    v["loop"]["max_attempts"] = 0
    directory = tmp_path / "run"
    with create_run(normalize_recipe(v, base_dir=tmp_path), run_dir=directory) as run:
        r = run.evaluate(run.root_id, "val", evaluation_id="official-ppt")
    assert r["complete"] and r["metrics"]["official_score"] == 1
    reports = {p: p.read_bytes() for p in directory.rglob("report.json") if "grading-evidence" in str(p)}
    assert reports
    with resume_run(directory) as run:
        assert run.evaluate(run.root_id, "val", evaluation_id="official-ppt") == r
    assert all(p.read_bytes() == b for p, b in reports.items())
