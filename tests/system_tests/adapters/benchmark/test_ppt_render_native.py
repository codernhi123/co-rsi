"""Opt-in existing-image PPT rendering through managed evaluation and recovery."""

import json
import os
import shutil

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe

pytestmark = pytest.mark.skipif(
    not os.environ.get("CORSI_TEST_PPTX"), reason="Requires declared synthetic PPTX and local rendering image"
)


@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.live_env
def test_ppt_managed_render_archive_and_resume(recipe_config, tmp_path):
    shutil.copyfile(os.environ["CORSI_TEST_PPTX"], tmp_path / "seed" / "deck.pptx")
    requirements = "Slide 2 is available for review"
    checks = [
        dict(
            id="page",
            source=requirements,
            method="contains",
            evidence=["page"],
            required=True,
            weight=1,
            params={"text": "data:image/png;base64,"},
            feedback=False,
        )
    ]
    manifest = tmp_path / "checks.json"
    manifest.write_text(
        json.dumps(
            [
                dict(
                    plan=dict(task_id="ppt-render", requirements=requirements, checks=checks),
                    split="val",
                    evidence=[
                        dict(
                            id="page",
                            source="artifact",
                            name="deck",
                            format="pptx_page",
                            selector={"slide": 2},
                            public=True,
                        )
                    ],
                    references={},
                )
            ]
        )
    )
    value = recipe_config
    value["target"]["include"] = ["deck.pptx"]
    value["target"]["adapter"] = dict(
        module="examples.configured_judge.src.target", name="FrozenArtifactsTarget", config={"files": {"deck": "deck.pptx"}}
    )
    value["scope"]["editable"] = ["deck.pptx"]
    value["evaluation"]["benchmark"] = dict(
        module="corsi.adapters.benchmark.configured.benchmark",
        name="ConfiguredBenchmark",
        config=dict(manifest=str(manifest), renderer_image="corsi-artifact-pilots:local"),
    )
    value["evaluation"]["primary_metric"] = "quality_lower_bound"
    value["evaluation"]["grading_timeout"] = 150
    value["loop"]["max_attempts"] = 0
    value["worker"] = None
    recipe = normalize_recipe(value, base_dir=tmp_path)
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        result = run.evaluate(run.root_id, "val", evaluation_id="ppt-val")
        assert result["complete"] is True
        assert result["metrics"]["required_pass"] == 1
    report_path = next((directory / "grading-evidence").rglob("judge/*.json"))
    report = json.loads(report_path.read_text())
    evidence = report["evidence"][0]
    assert evidence["metadata"]["rendered_page_count"] == 4
    assert len(list((directory / "grading-evidence").rglob("slide-*.png"))) == 4
    assert (directory / evidence["metadata"]["artifact"]["path"]).read_bytes().startswith(b"\x89PNG")
    archived = {
        p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (directory / "grading-evidence").rglob("*") if p.is_file()
    }
    with resume_run(directory) as run:
        assert run.evaluate(run.root_id, "val", evaluation_id="ppt-val") == result
    assert {
        p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (directory / "grading-evidence").rglob("*") if p.is_file()
    } == archived
