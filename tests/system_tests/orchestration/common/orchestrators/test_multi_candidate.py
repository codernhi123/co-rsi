# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A started batch recovers its generated edits, screened siblings and Train reports."""

import json
from types import SimpleNamespace

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.dispatch.worker import decode
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from tests.support.instruction_playbook_worker import OfflineModel as BaseModel
from tests.support.instruction_scoring import Target
from tests.support.recipe_components import Usage

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("direct_evaluation")
def test_multi_candidate_recovers_shared_generation_and_candidate_train(recipe_config, tmp_path):
    config = recipe_config
    path = "prompts/system.md"
    flow = config["orchestrator"]
    flow.update(use="multi_candidate", config=dict(candidate_count=2))
    flow["operators"]["filter"]["config"] = dict(required_entries={path: True})
    flow["operators"]["gate"]["config"] = dict(strict=True)
    flow["operators"]["diagnose"] = dict(
        use="gepa_reflection",
        config=dict(
            components=dict(instruction=[path]),
            optimization_object=dict(kind="instruction", paths=[path]),
        ),
    )
    flow["operators"]["optimize"] = dict(
        use="gepa_instruction",
        config=dict(
            objective="Improve",
            optimization_object=dict(kind="instruction", paths=[path]),
        ),
    )
    config["loop"].update(max_attempts=2, candidate_train=True)
    seed = tmp_path / "seed" / path
    seed.parent.mkdir(parents=True)
    seed.write_text("Keep interfaces")
    config["target"]["include"] = [path]
    config["target"]["adapter"] = dict(module=Target.__module__, name=Target.__name__)
    config["scope"]["editable"] = [path]
    config["worker"]["client"] = dict(module=__name__, name="Model")

    directory = tmp_path / "run"
    model_log = tmp_path / "model.jsonl"
    target_log = directory / "target-calls.jsonl"
    recipe = normalize_recipe(config, base_dir=tmp_path)
    first, second = ("attempt-0-candidate-0", "attempt-0-candidate-1")

    def interrupt_at(boundary):
        def interrupt(label):
            if label == boundary:
                raise InterruptedError(boundary)

        return interrupt

    def candidate_train_reports():
        return [
            row for row in read_report(directory)["evaluations"] if row["evaluation_id"].endswith(":candidate-train")
        ]

    with create_run(recipe, run_dir=directory) as run:
        root = run.root_id
        kernel = run._kernel
        kernel.checkpoint = interrupt_at("multi_candidate:generated")
        with pytest.raises(InterruptedError, match="multi_candidate:generated"):
            run.run()
        assert all(kernel.journal.get(f"{slot}:optimize") for slot in (first, second))
        assert not any(kernel.journal.get(f"call:{slot}:filter:identity") for slot in (first, second))

    generated = model_log.read_bytes()
    messages = [json.loads(line) for line in generated.splitlines()]
    assert len(messages) == 3
    assert messages[1] == messages[2]
    assert json.loads(messages[1][1]["content"])["optimization_object"]["paths"] == [path]
    assert [json.loads(row)["split"] for row in target_log.read_bytes().splitlines()] == ["val", "train"]
    assert not candidate_train_reports()

    with resume_run(directory) as run:
        kernel = run._kernel
        kernel.checkpoint = interrupt_at("promotion:committed")
        with pytest.raises(InterruptedError, match="promotion:committed"):
            run.run()
        first_terminal = kernel.archive.get(f"{first}:terminal")
        assert first_terminal["event"]["status"] == "promoted"
        assert kernel.archive.get(f"{second}:terminal") is None
        assert kernel.journal.get(f"call:{second}:gate:identity") is None
        second_filter = kernel.journal.get(f"call:{second}:filter:identity")
        first_candidate = first_terminal["event"]["candidate"]["snapshot_id"]
        assert decode(second_filter["input"])["screened_siblings"] == (first_candidate,)
    assert model_log.read_bytes() == generated
    (first_report,) = candidate_train_reports()
    assert first_report["evaluation_id"] == f"{first}:candidate-train"
    assert first_report["complete"] and first_report["snapshot_id"] == first_candidate

    with resume_run(directory) as run:
        kernel = run._kernel
        kernel.checkpoint = interrupt_at("gate:committed")
        with pytest.raises(InterruptedError, match="gate:committed"):
            run.run()
        assert kernel.archive.get(f"{first}:terminal") == first_terminal
        assert kernel.journal.get(f"call:{second}:filter:identity") == second_filter
        assert kernel.archive.get(f"reused:{second}:filter")
        assert kernel.journal.get(f"{second}:gate") is not None
        assert kernel.archive.get(f"{second}:terminal") is None
    scored_calls = target_log.read_bytes()
    reports = candidate_train_reports()
    assert len(reports) == 2 and reports[0] == first_report
    assert [row["evaluation_id"] for row in reports] == [
        f"{first}:candidate-train",
        f"{second}:candidate-train",
    ]
    assert reports[1]["complete"] and reports[1]["conditions"] == first_report["conditions"]

    with resume_run(directory) as run:
        result = run.run()
        first_node, second_node, failed_node, duplicate = run.candidates()[1:]
        assert [node["status"] for node in (first_node, second_node)] == ["promoted", "promoted"]
        assert [node["slot"] for node in (first_node, second_node)] == [0, 1]
        assert first_node["parent_snapshot_id"] == second_node["parent_snapshot_id"] == root
        assert result["selected_version"] == second_node["snapshot_id"] == reports[1]["snapshot_id"]
        selected = run._kernel.snapshots.load(result["selected_version"])
        assert selected.files[path].content == b"Check edge cases again"
        winner = second_node["snapshot_id"]
        assert duplicate["attempt_id"] == "attempt-1-candidate-1"
        assert duplicate["parent_snapshot_id"] == winner
        assert duplicate["status"] == "rejected_filter"
        assert duplicate["reason"] == "duplicate_instruction"
        assert duplicate["snapshot_id"] != first_candidate
        snapshots = run._kernel.snapshots
        assert snapshots.load(duplicate["snapshot_id"]).files[path] == (snapshots.load(first_candidate).files[path])
        assert failed_node["parent_snapshot_id"] == winner
        assert failed_node["snapshot_id"] is None
        failed = run._kernel.archive.get("attempt-1-candidate-0:terminal")["event"]
        assert failed["status"] == "failed"
        assert "may only write/replace declared optimization objects" in failed["reason"]
        assert not any(run._kernel.journal.get(f"call:attempt-1-candidate-{slot}:gate:identity") for slot in (0, 1))
    assert candidate_train_reports() == reports
    assert target_log.read_bytes().splitlines() == scored_calls.splitlines()
    assert [row["snapshot"] for row in map(json.loads, scored_calls.splitlines()) if row["split"] == "train"] == [
        root,
        first_candidate,
        winner,
    ]
    finished_messages = model_log.read_bytes()
    assert finished_messages.startswith(generated)
    assert len(finished_messages.splitlines()) == 6
    finished_calls = target_log.read_bytes()
    with resume_run(directory) as run:
        assert run.run() == result
    assert model_log.read_bytes() == finished_messages
    assert target_log.read_bytes() == finished_calls


class Model(BaseModel):
    async def invoke(self, *, messages):
        data = json.loads(messages[1]["content"])
        if "rollout" in data:
            return await super().invoke(messages=messages)
        earlier = [json.loads(row) for row in self.log.read_text().splitlines()]
        slot = sum("rollout" not in json.loads(row[1]["content"]) for row in earlier)
        proposals = (
            ("prompts/system.md", "Check edge cases"),
            ("prompts/system.md", "Check edge cases again"),
            ("outside.txt", "Forbidden edit"),
            ("prompts/system.md", "Check edge cases"),
        )
        path, content = proposals[slot]
        operation = dict(op="write", path=path, content=content)
        with self.log.open("a") as stream:
            stream.write(json.dumps(messages) + "\n")
        return SimpleNamespace(
            content=json.dumps(dict(operations=[operation])),
            usage_metadata=Usage(),
            response_model="offline",
        )
