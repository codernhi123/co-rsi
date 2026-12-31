"""Independent rule assertions plus real isolated seats and managed recovery."""

import hashlib
import json
from collections import Counter

import pytest
import yaml

from tests.support.paths import PROJECT

# Imports the shared transport's path fixture for native-session subprocesses.
from tests.unit_tests.adapters.worker.continuous_session.session_inputs import (
    fixture_import_path as fixture_import_path,
)

pytestmark = pytest.mark.live_env

ROOT = PROJECT
CASE = ROOT / "examples/tank_arena"


@pytest.mark.usefixtures("local_component_checks", "fixture_import_path")
def test_real_tank_recipe_group_evaluations_and_resume(tmp_path):
    from corsi.kernel.assembly import create_run, resume_run
    from corsi.kernel.recipe import normalize_recipe
    from tests.unit_tests.adapters.worker.continuous_session.session_inputs import config as session_config

    config = yaml.safe_load((CASE / "recipe-container.yaml").read_text())
    rules = dict(map_size=21, max_ticks=300, lives=3)
    config["target"]["source"] = str(CASE / "seed")
    config["target"]["adapter"]["config"] = rules
    config["evaluation"]["benchmark"]["config"] = rules
    config["loop"]["max_attempts"] = 1
    config["loop"]["total_timeout"] = 600
    session = dict(session_config(tmp_path)["session"], enabled=True)
    session.update(
        adapter=dict(module="tests.support.tank_arena", name="Driver"),
        driver=dict(trace=str(tmp_path / "turns"), env_names=["PYTHONPATH"]),
    )
    # Legacy session compatibility remains covered independently of the private
    # stateless production Worker selected by the tank Recipe.
    config["orchestrator"]["config"].update(
        persistent_sessions=True,
        showcase=False,
        report_train=False,
    )
    config["orchestrator"]["operators"]["optimize"] = dict(
        use="artifact_single_agent", config=dict(session=session, timeout=45)
    )
    directory = tmp_path / "run"

    def checkpoint(label):
        if label == "group:candidate-evaluations-recorded":
            raise RuntimeError("tank interruption before gate")

    with create_run(normalize_recipe(config, base_dir=CASE), run_dir=directory) as run:
        root_id = run.root_id
        run._kernel.checkpoint = checkpoint
        with pytest.raises(RuntimeError, match="tank interruption"):
            run.run()
    evidence = list((directory / "task-evidence").glob("*/summary.json"))
    assert len(evidence) == 60  # Baseline and four candidates × three seeds × four seats.
    identities = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in evidence}
    traces = {str(p): p.read_bytes() for p in (tmp_path / "turns").glob("*.json")}
    assert len(traces) == 4
    summaries = [json.loads(p.read_text()) for p in evidence]
    assert all(s["lifecycle"]["scope_closed"] for s in summaries)
    assert Counter(s["result"]["seed"] for s in summaries) == {101: 20, 211: 20, 307: 20}
    rotations = Counter((s["result"]["seed"], tuple(p["id"] for p in s["result"]["roster"])) for s in summaries)
    assert len(rotations) == 12 and set(rotations.values()) == {5}
    assert Counter(s["result"]["seed"] for s in summaries if s["snapshot"] == root_id) == {
        101: 4,
        211: 4,
        307: 4,
    }
    for summary in summaries:
        result = summary["result"]
        assert result["complete"] and result["reason"] in ("time_limit", "last_standing")
        changed = []
        for player in result["roster"]:
            expected = hashlib.sha256((CASE / f"seed/agents/{player['id']}/policy.js").read_bytes()).hexdigest()
            if expected != player["source_sha256"]:
                changed.append(player["id"])
        assert len(changed) <= 1
    with resume_run(directory) as run:
        result = run.run()
    assert result["selected_version"] == root_id
    assert {r["status"] for r in result["group_rounds"][0]["decisions"].values()} == {"rejected_gate"}
    with resume_run(directory) as run:
        assert run.run() == result
    assert identities == {
        str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in (directory / "task-evidence").glob("*/summary.json")
    }
    assert traces == {str(p): p.read_bytes() for p in (tmp_path / "turns").glob("*.json")}
