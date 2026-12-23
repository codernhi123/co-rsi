# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""GEPA experiment execution, archived selection and frozen transfer."""

import json

import pytest
import yaml

from corsi.application.experiment_run import execute
from corsi.application.resource_transfer import selected_resources
from tests.support.liteagent_http import provider
from tests.support.liteagent_search import offline_scene as offline_scene
from tests.support.prompt_method import write_prompt_method_config
from tests.unit_tests.run.experiment_configurations import configuration, write_single_config

pytestmark = pytest.mark.replay_e2e

MARKER = "REUSABLE_METHOD_RULE"


@pytest.mark.usefixtures("local_component_checks")
def test_gepa_admits_edit_probes_minibatch_and_stops_at_metric_budget(tmp_path, monkeypatch, offline_scene):
    method, benchmark = "gepa", "searchqa"
    config = write_prompt_method_config(tmp_path, monkeypatch, method, benchmark)
    root = tmp_path / "experiment"

    def reply(response):
        text = str(requests[-1]["messages"])
        response["choices"][0]["message"]["content"] = "42" if MARKER in text else "wrong"

    from corsi.application import harness

    model_log = tmp_path / "worker.jsonl"
    monkeypatch.setattr(
        harness,
        "worker_configuration",
        lambda *args, **kwargs: (
            {"client": "tests.system_tests.algorithm.gepa.test_gepa_experiment:ExperimentWorker"},
            {"log": str(model_log)},
        ),
    )
    with provider(transform=reply) as (llm, recorded):
        requests = recorded
        for key, value in dict(
            OPENAI_API_KEY=llm["api_key"],
            OPENAI_BASE_URL=llm["base_url"],
            MODEL_NAME="target-test",
            WORKER_MODEL_NAME="worker-test",
        ).items():
            monkeypatch.setenv(key, value)
        prepared, code = execute(root, config=config, offline=True, prepare_only=True)
        assert code == 0 and prepared["model_calls"] == 0 and not requests
        recipe = yaml.safe_load((root / "input/recipe.yaml").read_text())
        assert recipe["orchestrator"]["config"]["max_metric_calls"] == 7
        assert {
            stage: binding.get("name", binding.get("use"))
            for stage, binding in recipe["orchestrator"]["operators"].items()
        } == {
            "select": "gepa_pareto_selector",
            "rollout": "gepa_minibatch_sampler",
            "diagnose": "GEPAReflectionDiagnoser",
            "optimize": "GEPAInstructionMutator",
            "filter": "gepa_minibatch_guard",
            "gate": "population_admission_gate",
        }
        baseline_config = tmp_path / "baseline.yaml"
        write_single_config(
            baseline_config,
            configuration(
                benchmark=benchmark,
                method=method,
                mode="baseline",
                harness="liteagent",
                dataset="sampled",
                overrides=dict(
                    benchmark=dict(config=dict(counts=dict(train=2, val=1, test=1))),
                    agent=dict(target=dict(max_turns=1, max_tokens=256)),
                ),
            ),
        )
        baseline_root = tmp_path / "baseline"
        baseline, code = execute(baseline_root, config=baseline_config, offline=True, evaluate_only=True)
        assert code == 0 and baseline["final_complete"] and baseline["metrics"]["correct"] == 0
        assert len(requests) == 1 and requests[0]["model"] == "target-test"
        assert not model_log.exists()
        result, code = execute(root, resume=True, audit_final=True)
        workers = model_log.read_text().splitlines()
        assert len(workers) == 2
        assert all(
            marker not in line
            for line in workers
            for marker in ("VAL_QUESTION_", "TEST_QUESTION_", "GATE_QUESTION_", "SEALED_QUESTION_")
        )
        report = json.loads((root / "reports/report.json").read_bytes())
        assert code == 0 and result["final_complete"] and result["metrics"]["correct"] == 1, dict(
            code=code,
            score=result.get("metrics"),
            failures=[row.get("terminal", {}).get("event", {}).get("reason") for row in report["attempts"]],
            workers=len(workers),
        )
        assert report["selected_version"] != report["root_id"] and workers
        trains = [e for e in report["evaluations"] if e["split"] == "train"]
        assert len(trains) == 3
        assert len([e for e in trains if ":probe:" in e["evaluation_id"]]) == 1
        assert sum("[GEPA: diagnose]" in prompt for prompt in workers) == 1
        assert sum("[GEPA: optimize]" in prompt for prompt in workers) == 1
        cost_groups = json.loads((root / "reports/evolution.json").read_bytes())["cost_groups"]
        assert cost_groups["worker_diagnose"]["known_tokens"] == 30
        assert cost_groups["worker_optimize"]["known_tokens"] == 30
        assert report["attempts"][0]["terminal"]["event"]["status"] == "admitted"
        assert report["attempts"][1]["terminal"]["event"]["reason"] == "perfect_minibatch"
        assert report["reason"] == "metric_budget"
        evaluations = report["evaluations"]
        root_id, selected = report["root_id"], report["selected_version"]
        validation = [e for e in evaluations if e["split"] == "val"]
        assert [(e["snapshot_id"], e["metrics"]["correct"]) for e in validation] == [
            (root_id, 0),
            (selected, 1),
        ]
        assert any(
            row["snapshot_id"] == selected and row["metrics"]["correct"] == 1 and ":probe:" not in row["evaluation_id"]
            for row in trains
        )
        assert sum(e["planned"] for e in report["evaluations"] if e["split"] != "test") == 8
        assert len([e for e in report["evaluations"] if e["split"] == "test"]) == 1
        before = len(requests)
        restored, code = execute(root, resume=True, audit_final=True)
        assert code == 0 and restored["metrics"] == result["metrics"] and len(requests) == before
        provenance, files, _ = selected_resources(root / "run", ["prompt"])
        assert provenance["selected_version"] == report["selected_version"]
        assert MARKER.encode() in files["prompts/alternate.md"].content
        assert not (root / "input/source/prompts/system.md").exists()
        assert method.upper() in (root / "README.md").read_text()
        from argparse import Namespace

        from corsi.application.verify_experiment_pair import verify
        from corsi.report import command

        args = Namespace(output=root / "run", compare=baseline_root, index=False, refresh=False)
        comparison, code = command(args)
        assert code == 0 and comparison["delta"] == 1, comparison
        args.refresh = True
        direct, code = command(args)
        assert code == 0 and direct["final_complete"] and direct["metrics"] == result["metrics"]

        proof = verify(baseline_root, root, require_complete=True)
        assert proof["passed"] and proof["comparison_ready"]
        assert proof["actual_model_verified"] and proof["target_model"]["model"] == "target-test"
        assert len(requests) == before
        assert model_log.read_text().splitlines() == workers
        assert (
            sum(
                event["kind"] == "version_promoted"
                for event in (
                    json.loads(line)["event"] for line in (root / "run/archive.jsonl").read_text().splitlines()
                )
            )
            == 1
        )
        assert trains[0]["snapshot_id"] == report["root_id"]
        assert next(e for e in trains if ":probe:" in e["evaluation_id"])["snapshot_id"] == report["selected_version"]


@pytest.mark.usefixtures("local_component_checks")
def test_gepa_frozen_transfer_from_recorded_versions(tmp_path, monkeypatch, offline_scene):
    from corsi.contracts.models import FileState
    from corsi.kernel.assembly import create_run
    from corsi.kernel.recipe import load_recipe
    from corsi.substrate.storage.snapshot_store import build_snapshot

    config = tmp_path / "method.yaml"
    write_single_config(
        config,
        configuration(
            method="gepa",
            overrides=dict(
                benchmark=dict(config=dict(counts=dict(train=2, val=1, test=1))),
                agent=dict(target=dict(max_turns=1, max_tokens=256)),
            ),
        ),
    )
    root = tmp_path / "experiment"
    prepared, code = execute(root, config=config, offline=True, prepare_only=True)
    assert code == 0 and prepared["model_calls"] == 0
    recipe = load_recipe(root / "input/recipe.yaml")
    directory = root / "run"
    with create_run(recipe, run_dir=directory) as run:
        store = run._kernel.snapshots
        initial = store.load(run.root_id)
        changed = dict(initial.files)
        changed["prompts/system.md"] = FileState(MARKER.encode())
        selected = store.save(build_snapshot(changed, parent=initial))
        run._kernel.journal.put(
            "run:finished",
            {"reason": "metric_budget", "selected_version": selected.snapshot_id},
        )

    def reply(response):
        text = str(requests[-1]["messages"])
        response["choices"][0]["message"]["content"] = "42" if MARKER in text else "wrong"

    with provider(transform=reply) as (llm, requests):
        for key, value in dict(
            OPENAI_API_KEY=llm["api_key"],
            OPENAI_BASE_URL=llm["base_url"],
            MODEL_NAME="target-test",
        ).items():
            monkeypatch.setenv(key, value)
        transfer = tmp_path / "transfer.yaml"
        transfer_config = yaml.safe_load(config.read_text())
        transfer_config.pop("scope", None)
        transfer_config.pop("worker", None)
        transfer_config["orchestrator"] = dict(use="evaluation", config={}, operators={})
        transfer_config["loop"]["max_attempts"] = 0
        transfer.write_text(yaml.safe_dump(transfer_config))

        migrated, code = execute(
            tmp_path / "transfer",
            config=transfer,
            offline=True,
            evaluate_only=True,
            transfer={"from": str(root / "run"), "resources": ["prompt"]},
        )
        assert (
            code == 0
            and migrated["metrics"]["correct"] == 1
            and [call["model"] for call in requests] == ["target-test"]
        )
        migrated_report = json.loads((tmp_path / "transfer/reports/report.json").read_bytes())
        assert migrated_report["attempts"] == []
        assert [e["split"] for e in migrated_report["evaluations"]] == ["test"]
        recorded_transfer = json.loads((tmp_path / "transfer/input/transfer-provenance.json").read_bytes())
        assert "source_method" not in recorded_transfer
        assert recorded_transfer["root_id"] == initial.snapshot_id
        assert recorded_transfer["selected_version"] == selected.snapshot_id
        selected = tmp_path / "composed-transfer.yaml"
        write_single_config(
            selected,
            configuration(
                benchmark="searchqa",
                method="gepa",
                mode="baseline",
                dataset="sampled",
                overrides=dict(
                    benchmark=dict(config=dict(counts=dict(train=2, val=1, test=1))),
                    agent=dict(target=dict(max_turns=1, max_tokens=256)),
                ),
            ),
        )
        output = tmp_path / "composed-transfer"
        from corsi.application import experiment_run

        def interrupt_prepare(*args, **kwargs):
            raise InterruptedError("interrupted before transfer preparation")

        with monkeypatch.context() as stopped:
            stopped.setattr(experiment_run, "_prepare", interrupt_prepare)
            with pytest.raises(InterruptedError, match="before transfer preparation"):
                execute(
                    output,
                    config=selected,
                    offline=True,
                    evaluate_only=True,
                    transfer={"from": str(root / "run"), "resources": ["prompt"]},
                )
        receipt = output / "reports/experiment.json"
        before_receipt = receipt.read_bytes()
        parsed_receipt = json.loads(before_receipt)
        loaded_experiment = parsed_receipt["experiment"]
        assert "schema_version" not in loaded_experiment["config"]
        assert "transfer" not in loaded_experiment["config"]
        assert parsed_receipt["transfer"] == {
            "from": str((root / "run").resolve()),
            "resources": ["prompt"],
        }
        assert loaded_experiment["config"]["target"]["kind"] == "agent"
        assert not (output / "input/recipe.yaml").exists()
        calls_before = len(requests)
        tampered = dict(parsed_receipt, transfer={"from": str((root / "run").resolve()), "resources": ["skill"]})
        try:
            receipt.write_text(json.dumps(tampered))
            with pytest.raises(ValueError, match="Frozen experiment operation changed"):
                execute(output, resume=True, offline=True, evaluate_only=True)
        finally:
            receipt.write_bytes(before_receipt)
        assert receipt.read_bytes() == before_receipt
        assert not (output / "input/recipe.yaml").exists()
        assert len(requests) == calls_before
        result, code = execute(output, resume=True, offline=True, evaluate_only=True)
        assert (
            code == 0
            and result["metrics"]["correct"] == 1
            and [call["model"] for call in requests] == ["target-test", "target-test"]
        )
        report = json.loads((output / "reports/report.json").read_text())
        assert report["reason"] == "evaluation_only" and report["attempts"] == []
        assert report["operators"] == {} and [row["split"] for row in report["evaluations"]] == ["test"]
        frozen = yaml.safe_load((output / "input/recipe.yaml").read_text())
        assert frozen["worker"] is None


class ExperimentWorker:
    """Deterministic text worker for the public Experiment smoke trajectory."""

    metering = "external"

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        from tests.support.recipe_components import OfflineModel

        return OfflineModel.normalize_config(config, base_dir=base_dir)

    def __init__(self, log):
        from pathlib import Path

        self.log = Path(log)

    async def invoke(self, *, messages):
        import json
        from types import SimpleNamespace

        from tests.support.recipe_components import Usage

        with self.log.open("a") as stream:
            stream.write(json.dumps(messages) + "\n")
        if "[GEPA: diagnose]" in str(messages):
            payload = dict(
                summary="Improve the instruction",
                findings=[
                    dict(
                        observation="Incorrect format",
                        hypothesis="Add format guidance",
                        task_ids=[],
                        paths=["prompts/alternate.md"],
                        components=["prompt"],
                        insufficient_evidence="",
                    )
                ],
            )
        else:
            payload = dict(
                operations=[
                    dict(
                        op="write",
                        path="prompts/alternate.md",
                        content="Follow the task format. REUSABLE_METHOD_RULE",
                    )
                ]
            )
        return SimpleNamespace(content=json.dumps(payload), usage_metadata=Usage(), response_model="offline")
