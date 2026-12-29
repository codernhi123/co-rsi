# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A registered Orchestrator publishes decisions with independently evaluated references."""

from pathlib import Path

import pytest
import yaml

from corsi.contracts.models import DiagnosisReport
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.dispatch.worker import encode
from corsi.kernel.recipe import load_recipe
from corsi.report.reporting import read_report
from tests.support.benchmark import prepare_benchmark
from tests.support.recipe import make_config
from tests.support.recipe_components import Benchmark

pytestmark = pytest.mark.replay_e2e


class SearchBenchmark(Benchmark):
    @classmethod
    def prepare(cls, config, context):
        private = context.write_json("private/answer.json", {"answer": 1})
        return prepare_benchmark(
            cls,
            [
                dict(task_id=name, content_id=f"input-{name}", split=split, public_input={})
                for name, split in (("a", "train"), ("b", "train"), ("v", "val"), ("t", "test"))
            ],
            private=[private],
            grading={"answer": private},
        )


class RenameOptimize:
    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return config

    def optimize(self, candidate, diagnosis, ctx):
        candidate.write_bytes(
            "solver.py",
            candidate.read_bytes("solver.py")
            + "".join(f"# {line}\n" for line in diagnosis.summary.splitlines()).encode(),
        )


def normalize_config(config):
    return config


def prepare(config, **kwargs):
    return config, {}, False


class Orchestrator:
    def recover(self, ctx):
        pass

    def run(self, ctx):
        rt, root = ctx.runtime, ctx.root
        assert [task.task_id for task in rt.tasks] == ["a", "b", "v"]
        with pytest.raises(InvalidEvaluationResult, match="Test is sealed"):
            rt.evaluate("sealed", root, "test")
        initial = rt.evaluate("baseline-train", root, "train")

        def generate(attempt, parent, *, sources=(), source_attempts=(), references=()):
            rt.start(attempt, parent=parent)
            summary = "\n".join(
                [attempt]
                + [
                    rt.view(source_id).files["solver.py"].decode().splitlines()[-1].removeprefix("# ")
                    for source_id in sources
                ]
            )
            cand_snap, _receipt = rt.edit(
                f"{attempt}:optimize",
                parent,
                rt.operator_spec("optimize"),
                request=DiagnosisReport(parent, summary),
                origin_parent_id=parent,
                slot="optimize",
            )
            diff = rt.state.diff(cand_snap.snapshot_id, against=parent)
            mutation = {"snapshot_id": cand_snap.snapshot_id, "diff": encode(diff.files)}
            rt.record_candidate(
                attempt, parent, mutation, initial, additional_sources=source_attempts, reference_evaluations=references
            )
            return mutation["snapshot_id"]

        base = generate("attempt-0", root)
        donor_one = generate("attempt-1", root)
        donor_two = generate("attempt-2", root)
        reference = generate("attempt-3", root)
        rt.evaluate("independent", reference, "train", "attempt-3", task_ids=["a"])
        rt.evaluate("donor-triage", donor_one, "train", "attempt-1", task_ids=["a"])
        rt.evaluate("other-donor-triage", donor_two, "train", "attempt-2", task_ids=["a"])
        rt.commit_candidate_decision(
            "attempt-1",
            candidate_id=donor_one,
            status="dead",
            reason="Pruned after triage",
            candidate_evaluations=["donor-triage"],
        )
        rt.commit_candidate_decision(
            "attempt-2",
            candidate_id=donor_two,
            status="specialist",
            reason="Retained for one task",
            candidate_evaluations=["other-donor-triage"],
        )
        candidate = generate(
            "attempt-4",
            base,
            sources=[donor_one, donor_two],
            source_attempts=["attempt-1", "attempt-2"],
            references=["independent"],
        )
        content = rt.view(candidate).files["solver.py"].decode()
        assert "# attempt-0" in content and "# attempt-1\n# attempt-2" in content
        rt.evaluate("triage", candidate, "train", "attempt-4", task_ids=["a"])
        rt.evaluate("retest", candidate, "train", "attempt-4", task_ids=["b"])
        rt.commit_candidate_decision(
            "attempt-4",
            candidate_id=candidate,
            status="promoted",
            reason="Won the retest",
            candidate_evaluations=["triage", "retest"],
            reference_evaluations=["independent", "other-donor-triage"],
            attachments={"climb": "attempt-3", "specialist": "attempt-2"},
        )
        marker = Path(ctx.config["marker"])
        if not marker.exists():
            marker.touch()
            raise InterruptedError("after verdict, before selection")
        return rt.finish_candidate_search(
            "search_done",
            retained_attempts=["attempt-2", "attempt-4"],
            selected_attempt="attempt-4",
            evaluation_id="retest",
        )


def test_actual_search_decisions_resume_and_read_in_report(tmp_path, monkeypatch):
    from corsi.orchestration.orchestrator import BUILTINS

    monkeypatch.setitem(BUILTINS, "candidate-search-test", __name__)
    config = make_config(tmp_path)
    flow = config["orchestrator"]
    flow.update(use="candidate-search-test", config={"marker": str(tmp_path / "verdict")})
    flow["operators"]["optimize"] = dict(module=__name__, name="RenameOptimize")
    config["evaluation"]["benchmark"] = dict(module=__name__, name="SearchBenchmark")
    config["loop"]["max_attempts"] = 8
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(config))
    directory = tmp_path / "run"
    with create_run(load_recipe(path), run_dir=directory) as run:
        with pytest.raises(InterruptedError, match="after verdict"):
            run.run()
    provisional = read_report(directory)
    nodes = {row["node_id"]: row for row in provisional["evolution_tree"]["nodes"]}
    candidate = nodes["attempt-4"]
    assert candidate["parent_node_id"] == "attempt-0"
    assert [row["attempt_id"] for row in candidate["generation"]["additional_sources"]] == [
        "attempt-1",
        "attempt-2",
    ]
    assert {name: row["attempt_id"] for name, row in candidate["search_decision"]["attachments"].items()} == {
        "climb": "attempt-3",
        "specialist": "attempt-2",
    }
    assert [nodes[f"attempt-{i}"]["search_decision"]["status"] for i in (1, 2, 4)] == [
        "dead",
        "specialist",
        "promoted",
    ]
    assert [row["evaluation_id"] for row in candidate["search_decision"]["reference_evaluations"]] == [
        "independent",
        "other-donor-triage",
    ]
    assert "selected_search" not in provisional

    with resume_run(directory) as run:
        final = run.run()
    report = read_report(directory)
    assert report["evaluations"] == provisional["evaluations"]
    assert final["selected_version"] == candidate["snapshot_id"]
    assert (
        report["selected_search"]
        == final["selected_search"]
        == {
            "attempt_id": "attempt-4",
            "evaluation": {"run_id": report["run_id"], "evaluation_id": "retest"},
        }
    )
    assert "selected_evaluation" not in report
    assert [row["node_id"] for row in report["evolution_tree"]["nodes"] if row["eligible"]] == [
        "attempt-2",
        "attempt-4",
    ]
