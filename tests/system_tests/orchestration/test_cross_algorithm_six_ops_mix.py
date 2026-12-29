# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""End-to-end replay ST proving Proposal §5.1's real 6-way cross-algorithm operator mix."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.recipe_components import Benchmark as BaseBenchmark
from tests.support.recipe_components import OfflineModel as BaseModel
from tests.support.recipe_components import Target as BaseTarget
from tests.support.recipe_components import Usage

pytestmark = pytest.mark.replay_e2e


class _MixBenchmark(BaseBenchmark):
    metrics = {
        "score": dict(unit="count", direction="maximize", aggregation="mean", zero_is_failure=True),
        "cost": dict(unit="calls", direction="minimize", aggregation="mean"),
    }
    failure_scores = {"score": 0.0, "cost": 100.0}

    @classmethod
    def prepare(cls, config, context):
        result = super().prepare(config, context)
        train = next(t for t in result["tasks"] if t["split"] == "train")
        result["tasks"] = [t for t in result["tasks"] if t["split"] != "train"] + [
            dict(train, task_id=f"train-{i}", content_id=f"q{i}", public_input={"value": i})
            for i in range(2)
        ]
        return result

    def grade(self, task, output, *, timeout):
        del task, timeout
        return dict(scores={"score": float(output["payload"]), "cost": 1.0}, artifacts=[])


class _MixTarget(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        del timeout
        root_dir = Path(self.runtime["directory"])
        with (root_dir / "target-calls.log").open("a", encoding="utf-8") as stream:
            stream.write(f"{task.split}:{task.task_id}\n")
        store = SnapshotStore(root_dir, FileRules(lambda _: True, "mix"))
        source = store.load(snapshot_id).files["solver.py"].content.decode("utf-8")
        improved = "return 2" in source
        if task.split == "val":
            score = 1.0 if improved else 0.0
        else:
            score = 1.0 if improved else (1.0 if task.task_id == "train-1" else 0.0)
        return dict(status="completed", output=score, elapsed=0.01)


class _MixModel(BaseModel):
    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        text = "\n".join(str(m.get("content", "")) for m in messages)
        if "Review the actual parent-to-candidate change" in text:
            content = json.dumps({"accept": True, "reason": "Clean reusable fix."})
        else:
            content = json.dumps({"solver.py": "def solve():\n    return 2\n"})
        return SimpleNamespace(content=content, usage_metadata=Usage(), response_model="offline")


@pytest.mark.usefixtures("direct_evaluation")
def test_real_six_way_cross_algorithm_mix_on_default_orchestrator(recipe_config, tmp_path):
    """Run real DGM + GEPA + AHE + SkillOpt + [ResourceGuard, Novelty, RRSI] + RetentionCostGate."""
    recipe_config["target"]["adapter"] = {"module": __name__, "name": "_MixTarget"}
    recipe_config["evaluation"]["benchmark"] = {
        "module": __name__,
        "name": "_MixBenchmark",
        "config": {"log": "bench.log"},
    }
    recipe_config["evaluation"]["primary_metric"] = "score"
    recipe_config["worker"]["client"] = {
        "module": __name__,
        "name": "_MixModel",
        "config": {"log": "model.jsonl"},
    }
    recipe_config["loop"]["max_attempts"] = 1
    recipe_config["orchestrator"]["operators"] = {
        "select": {"use": "dgm_archive_selector", "config": {"method": "score_child_prop", "seed": 7}},
        "rollout": {"use": "gepa_minibatch_sampler", "config": {"minibatch_size": 2, "seed": 7}},
        "diagnose": {"use": "ahe_debugger", "config": {"use_debugger": False, "max_evidence_chars": 4000}},
        "optimize": {"use": "skillopt_update", "config": {"merge_batch_size": 2, "edit_budget": 2}},
        "filter": [
            {"use": "resource_guard", "config": {"required_entries": {"solver.py": True}}},
            {
                "use": "novelty_and_minibatch_guard",
                "config": {
                    "similarity_threshold": 0.99,
                    "sample_size": 1,
                    "min_gain": 0.0,
                    "syntax_check": True,
                },
            },
            {"use": "rrsi_critic", "config": {"max_input_chars": 16384}},
        ],
        "gate": {
            "use": "retention_cost_gate",
            "config": {
                "cost_metric": "cost",
                "success_threshold": 1.0,
                "min_retention": 1.0,
                "min_gain": 0.0,
                "max_cost": 10.0,
            },
        },
    }
    directory = tmp_path / "run"
    recipe = normalize_recipe(recipe_config, base_dir=tmp_path)
    with create_run(recipe, run_dir=directory) as run:
        result = run.run()
        archive = run._kernel.archive
        eval_ids = [row["event"]["evaluation_id"] for row in archive.query(kind="evaluation_recorded")]
        assert "attempt-0:probe:filter" in eval_ids
        term_event = result["attempts"][0]["terminal"]["event"]
        assert term_event["status"] == "promoted", term_event.get("reason")
        assert len(result["versions"]) == 2
        records = run._kernel.run_state.records()
        assert any(rec.tier == "retained" and rec.snapshot_id == result["versions"][-1] for rec in records)
        artifact_names = {p.stem for p in (archive.directory / "executions").glob("*/artifacts/*.json")}
        assert "skillopt-patch" in artifact_names
        assert "filter-metadata" in artifact_names
        target_calls = (directory / "target-calls.log").read_text(encoding="utf-8").splitlines()
        model_calls = (tmp_path / "model.jsonl").read_text(encoding="utf-8").splitlines()

    with resume_run(directory) as resumed:
        resumed_result = resumed.run()
    assert resumed_result == result
    assert (directory / "target-calls.log").read_text(encoding="utf-8").splitlines() == target_calls
    assert (tmp_path / "model.jsonl").read_text(encoding="utf-8").splitlines() == model_calls
