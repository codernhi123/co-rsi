# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Recipe configuration, assembly and persistent execution contracts."""

import json
from pathlib import Path

import pytest

from corsi.kernel import assembly
from corsi.kernel.assembly import create_run, resume_run
from corsi.report.reporting import read_report
from tests.support.recipe import journal, resolve

pytestmark = pytest.mark.replay_e2e


def test_full_pipeline_resume_saved_inputs_and_closed_handle(recipe_config, tmp_path, monkeypatch):
    monkeypatch.setenv("CORSI_MODEL_NAME", "wrong-model")
    monkeypatch.setenv("CORSI_MODEL_API_BASE", "https://wrong.example.invalid")
    monkeypatch.setenv("CORSI_MODEL_API_KEY", "rotation-secret-first")
    recipe = resolve(recipe_config, tmp_path)
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        run_id, root = run.run_id, run.root_id
        saved = json.loads((directory / assembly.recipe_identity_path()).read_bytes())
        assert "orchestrator_implementation" not in saved
        assert "orchestrator_implementation" not in run._kernel.config
        assert not (tmp_path / "model.jsonl").exists()

    (tmp_path / "seed/solver.py").unlink()
    (tmp_path / "seed").rmdir()
    monkeypatch.setenv("CORSI_MODEL_API_KEY", "rotation-secret-second")
    with resume_run(directory) as run:
        assert run._kernel.journal.get("recipe:identity") == saved
        assert saved["config"]["worker"]["model_name"] == "offline"
        result = run.run()
        assert result["attempts"][0]["terminal"]["event"]["status"] == "promoted"
        assert result["usage"]["known_tokens"] == 30
        assert run.run() == result
        audit = run.audit(result["selected_version"])
        assert audit["metrics"]["score"] == 1
    with pytest.raises(RuntimeError, match="closed"):
        run.run()
    before = read_report(directory)
    with resume_run(directory) as restored:
        assert restored.run_id == run_id and restored.root_id == root
        assert restored.run() == result
        assert restored.audit(result["selected_version"]) == audit
    after = read_report(directory)
    assert after["usage"] == before["usage"]
    assert after["evaluations"] == before["evaluations"]
    assert len((tmp_path / "model.jsonl").read_text().splitlines()) == 1
    assert len((tmp_path / "prepare.log").read_text().splitlines()) == 1
    events = [json.loads(line)["event"] for line in (directory / "archive.jsonl").read_text().splitlines()]
    assert len({e["record_id"] for e in events}) == len(events)
    for path in directory.rglob("*"):
        if path.is_file():
            content = path.read_bytes()
            assert b"rotation-secret-first" not in content
            assert b"rotation-secret-second" not in content


@pytest.mark.usefixtures("local_component_checks")
def test_captured_prices_and_fixed_deadline(recipe_config, tmp_path, monkeypatch):
    price = tmp_path / "prices.yaml"
    price.write_bytes(Path("corsi/substrate/model/model_prices.example.yaml").read_bytes())
    recipe_config["loop"]["budget"]["price_file"] = str(price)
    directory = tmp_path / "run"
    model = ("example", "fixed-model")
    with create_run(resolve(recipe_config, tmp_path), run_dir=directory) as run:
        saved = journal(directory, run.run_id).get("recipe:identity")
        expected_price = run._kernel.meter.prices.get(model)
        assert expected_price is not None
    price.unlink()
    monkeypatch.setenv("CORSI_PRICES_FILE", "/missing/prices.json")
    with resume_run(directory) as run:
        assert journal(directory, run.run_id).get("recipe:identity") == saved
        assert run._kernel.meter.prices.get(model) == expected_price
        monkeypatch.setattr(assembly.time, "time", lambda: saved["deadline"] + 1)
        result = run.run()
        assert journal(directory, run.run_id).get("run")["deadline"] == saved["deadline"]
        assert result["reason"] == "deadline"
        assert result["attempts"] == []
        assert not (tmp_path / "model.jsonl").exists()
