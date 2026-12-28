# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the recorded history and import through the public CLI."""

import json
import os

import pytest
import yaml

from corsi.substrate.configuration import fields
from tests.support.recipe_components import Benchmark, Target
from tests.unit_tests.algorithm.gepa.gepa_scoring import gepa_config as gepa_config
from tests.unit_tests.cli.commands import checked, contents

pytestmark = pytest.mark.replay_e2e


def run_through_first_selection(run):
    """Stop after the real selector has consumed and committed its branch inputs."""

    def stop_after_selection(label):
        if label == "select:committed":
            raise RuntimeError("selection committed")

    run._kernel.checkpoint = stop_after_selection
    with pytest.raises(RuntimeError, match="selection committed"):
        run.run()


@pytest.mark.usefixtures("direct_evaluation")
def test_multi_candidate_checkpoint_and_candidate_branch(recipe_config, tmp_path):
    from corsi.kernel.assembly import resume_run

    recipe_config["loop"]["max_attempts"] = 2
    recipe_config["orchestrator"]["use"] = "multi_candidate"
    recipe_config["orchestrator"]["config"] = {"candidate_count": 2}
    # Edit only the candidate used to start the fresh branch. Both slots still run.
    recipe_config["orchestrator"]["operators"]["optimize"] = {
        "module": __name__,
        "name": "EditSelectedSlot",
        "config": {"attempt": "attempt-0-candidate-1"},
    }
    recipe = tmp_path / "recipe.yaml"
    recipe.write_text(yaml.safe_dump(recipe_config))
    source = tmp_path / "source"
    result = checked("run", "--recipe", recipe, "--output", source, "--format", "json")
    catalog = checked("checkpoint", "list", "--source", source, entry="module")
    run_id = catalog["source_run_id"]
    assert result["run_id"] == run_id
    assert [row["completed_round"] for row in catalog["checkpoints"]] == [1, 2]
    assert len(catalog["candidates"]) == 5
    before = contents(source)
    common = ("--source", source, "--source-run-id", run_id)
    point = ("--checkpoint-id", "round:1")
    continued = tmp_path / "continued"
    preview = checked("checkpoint", "preview", *common, *point)
    branch = checked("checkpoint", "create", *common, *point, "--output", continued)
    assert {key: branch[key] for key in preview} == preview
    assert branch["start_round"] == 2

    from corsi.kernel.checkpoint.catalog import committed, open_source
    from corsi.kernel.dispatch.worker import decode

    def selected_input(directory):
        archive, _, _ = open_source(directory)
        choice = decode(committed(archive, "call:attempt-1-candidate-0:select:identity")["input"])
        rollout = decode(committed(archive, "call:attempt-1-candidate-0:rollout:identity")["input"])
        return choice["versions"], choice["history"], choice["ctx"].config["seed"], rollout["tasks"]

    natural = selected_input(source)
    root = next(row for row in catalog["candidates"] if row["node_id"] == "attempt-0-candidate-1")
    fresh = tmp_path / "fresh"
    limits = tmp_path / "candidate-limits.yaml"
    limits.write_text(yaml.safe_dump({"loop": {"max_attempts": 1}}))
    candidate = checked(
        "checkpoint",
        "create",
        *common,
        "--node-id",
        root["node_id"],
        "--snapshot-id",
        root["snapshot_id"],
        "--output",
        fresh,
        "--override",
        limits,
    )
    assert candidate["start_round"] == 1
    assert candidate["branched_from"]["snapshot_id"] == root["snapshot_id"]
    assert len({run_id, branch["run_id"], candidate["run_id"]}) == 3
    alternate = checked(
        "checkpoint",
        "preview",
        *common,
        "--node-id",
        root["node_id"],
        "--snapshot-id",
        "not-the-selected-snapshot",
        code=2,
    )
    assert alternate["checks"][-1]["reason"] == "Selected node does not own the specified snapshot"
    assert contents(source) == before
    source.rename(tmp_path / "moved")
    finished = checked("run", "--resume", "--output", continued, "--format", "json")
    assert finished["run_id"] == branch["run_id"]
    facts = [json.loads(line)["event"] for line in (continued / "archive.jsonl").read_text().splitlines()]
    started = [fact["attempt_id"] for fact in facts if fact["kind"] == "attempt_started"]
    assert started[0] == "attempt-1-candidate-0"
    assert checked("run", "--resume", "--output", continued, "--format", "json") == finished
    assert selected_input(continued) == natural

    with resume_run(fresh) as run:
        assert run.run_id == candidate["run_id"]
        assert run._kernel.snapshots.load(run.root_id).files["solver.py"].content == b"def solve():\n    return 2\n"
        run_through_first_selection(run)
        starts = run._kernel.archive.query(kind="attempt_started")
        assert starts[0]["event"]["attempt_id"] == "attempt-0-candidate-0"
        selection = run._kernel.journal.get("attempt-0-candidate-0:select")["value"]
        assert decode(selection).parent_id == run.root_id


@pytest.mark.usefixtures("local_component_checks")
def test_multi_candidate_uses_current_consumer_conditions_after_same_binding_upgrade(
    recipe_config, tmp_path, monkeypatch
):
    from corsi.kernel.assembly import create_run, resume_run
    from corsi.kernel.checkpoint import branch, catalog
    from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
    from corsi.kernel.recipe import normalize_recipe

    monkeypatch.delenv("CORSI_TEST_GRADER_REVISION", raising=False)
    recipe_config["evaluation"]["benchmark"].update(module=__name__, name="VersionedBenchmark")
    recipe_config["target"]["adapter"].update(module=__name__, name="VersionedTarget")
    flow = recipe_config["orchestrator"]
    flow["use"], flow["config"] = "multi_candidate", {"candidate_count": 2}
    flow["operators"]["optimize"] = {
        "module": "tests.support.workspace_edit",
        "name": "WorkspaceEdit",
    }
    flow["operators"]["filter"] = {"module": __name__, "name": "AllowRepeatedSnapshots"}
    source = tmp_path / "source"
    with create_run(normalize_recipe(recipe_config, base_dir=tmp_path), run_dir=source) as run:
        run.run()
    listed = catalog.history(source)
    first = [node for node in listed["candidates"] if node["round"] == 1]
    assert [node["slot"] for node in first] == [0, 1]
    assert first[0]["snapshot_id"] == first[1]["snapshot_id"]
    assert first[0]["node_id"] != first[1]["node_id"]
    assert all(node["scores"].get("val") == {"score": 1} for node in first), [
        (node["slot"], node["status"], node["scores"]) for node in first
    ]
    point = dict(source_run_id=listed["source_run_id"], checkpoint_id="round:1")
    overrides = {"loop": {"max_attempts": 2}}
    for revision in (  # test-lint: allow-loop (branches one source run across sequential revisions sharing prepare.log)
        "compatible-upgrade",
        "changed-target",
        "changed-conditions",
    ):
        monkeypatch.setenv("CORSI_TEST_GRADER_REVISION", revision)
        output = tmp_path / revision
        preview = branch.preview(source, selection=point, overrides=overrides)
        branch.create(source, output, selection=point, overrides=overrides)
        changed = revision != "compatible-upgrade"
        rebuild = revision == "changed-conditions"
        assert preview["rebuild"] == (["benchmark"] if rebuild else [])
        assert bool(preview["previous_scores"]) == changed
        assert bool(preview["inherit"]["evaluations"]) != changed
        if not changed:
            monkeypatch.setenv("CORSI_TEST_GRADER_REVISION", "changed-target")
            with pytest.raises(ValueError, match="Imported evaluation conditions changed"):
                with resume_run(output):
                    pytest.fail("Changed conditions reached the runner")
            assert not list((output / "executions").iterdir())
            monkeypatch.setenv("CORSI_TEST_GRADER_REVISION", revision)
        with resume_run(output) as run:
            run_through_first_selection(run)
            assert run._kernel.journal.get("attempt-1-candidate-0:select")
            events = [row["event"] for row in run._kernel.archive.query(kind="evaluation_recorded")]
            validation = [event for event in events if event["purpose"] == "val"]
            if changed:
                assert all(event["conditions"]["grader_id"].endswith("-new-protocol") == rebuild for event in events)
                for event in validation:
                    report = EvaluationRecorder(run._kernel.archive).load(event["evaluation_id"])[-1]["report"]
                    assert report["conditions"].get("require_all_attempted", False) == (revision == "changed-target")
                assert len(validation) == len(preview["reevaluate"]) == 2
                assert not any(event["metadata"].get("imported_from") for event in events)
            else:
                assert validation and all(event["metadata"].get("imported_from") for event in validation)
                assert preview["reevaluate"] == []
        assert len((tmp_path / "prepare.log").read_text().splitlines()) == (2 if rebuild else 1)


@pytest.mark.usefixtures("local_component_checks")
def test_tree_checkpoint_preserves_frontier_lineage_and_next_round(recipe_config, tmp_path):
    from corsi.kernel.assembly import create_run, resume_run
    from corsi.kernel.checkpoint import branch, catalog
    from corsi.kernel.dispatch.worker import decode
    from corsi.kernel.recipe import normalize_recipe

    components = __name__
    recipe_config["target"]["adapter"] = dict(module=components, name="TreeScoreTarget")
    recipe_config["loop"].update(
        max_attempts=2,
        scheduling=dict(quotas=dict(search=dict(frontier=2), compute=dict(slots=2))),
    )
    flow = recipe_config["orchestrator"]
    flow.update(use="tree_exploration", config=dict(parents_per_round=2, optimization_workers=2))
    flow["operators"].update(
        select=dict(
            use="batch_function_selector",
            config=dict(
                count=2,
                function=dict(
                    module="corsi.orchestration.operator.select.quality_exploration",
                    name="select_parents",
                ),
            ),
        ),
        rollout=dict(
            use="cached_failure_sampler",
            config=dict(
                sample_size=1,
                exploration_fraction=0.0,
                success_threshold=2.0,
            ),
        ),
        diagnose=dict(module=components, name="TreeJointDiagnosis"),
        optimize=dict(module=components, name="EditSelectedSlot", config=dict(attempt="attempt-0-branch-0")),
    )
    source = tmp_path / "natural-tree"

    def interrupt(label):
        if label == "evolution:round-committed":
            raise RuntimeError("after formal tree commit")

    with create_run(normalize_recipe(recipe_config, base_dir=tmp_path), run_dir=source) as run:
        run._kernel.checkpoint = interrupt
        with pytest.raises(RuntimeError, match="after formal tree commit"):
            run.run()
    assert not catalog.history(source)["checkpoints"]

    with resume_run(source) as run:
        natural = run.run()
        assert natural["reason"] == "attempt_limit", natural
        journal = run._kernel.journal
        plan = journal.get("round-1:plan")
        parents = decode(journal.get("attempt-1-selection:select")["value"])
        rollouts = {slot: decode(journal.get(f"attempt-1-branch-{slot}:rollout")["value"]) for slot in range(2)}
        root = run.root_id
    best = natural["selected_version"]
    assert plan["versions"] == [root, best]
    assert best != root
    assert parents.parent_ids == (best, root)
    assert any(node["status"] == "no_change" for node in plan["tree"]["nodes"])
    assert rollouts[1].reuse_result_id.startswith("attempt-0-branch-")

    history = checked("checkpoint", "list", "--source", source)
    output = tmp_path / "tree-round-branch"
    created = checked(
        "checkpoint",
        "create",
        "--source",
        source,
        "--source-run-id",
        natural["run_id"],
        "--checkpoint-id",
        "round:1",
        "--output",
        output,
    )
    assert created["start_round"] == 2
    assert set(created["snapshots"]) == {root, best}
    with pytest.raises(ValueError, match="scoring-dependent state"):
        branch.preview(
            source,
            selection=dict(source_run_id=natural["run_id"], checkpoint_id="round:1"),
            overrides={"evaluation": {"repetitions": 2}},
        )
    candidate = next(item for item in history["candidates"] if item["snapshot_id"] == best)
    single = tmp_path / "tree-candidate-branch"
    branch.create(
        source,
        single,
        selection={key: candidate[key] for key in ("source_run_id", "node_id", "snapshot_id")},
        overrides={"loop": {"max_attempts": 1}},
    )
    source.rename(tmp_path / "offline-tree-source")
    (tmp_path / "seed/solver.py").unlink()

    with resume_run(output) as run:
        continued = run.run()
        journal = run._kernel.journal
        assert continued["selected_version"] == best
        assert journal.get("round-1:plan") == plan
        assert decode(journal.get("attempt-1-selection:select")["value"]) == parents
        for slot, rollout in rollouts.items():
            assert decode(journal.get(f"attempt-1-branch-{slot}:rollout")["value"]) == rollout
        attempts = run._kernel.archive.query(kind="attempt_started")
        assert attempts and all(row["event"]["attempt_id"].startswith("attempt-1-") for row in attempts)
        assert all(
            row["event"]["metadata"].get("imported_from")
            for row in run._kernel.archive.query(kind="evaluation_recorded")
            if row["event"]["evaluation_id"].startswith(("baseline", "attempt-0-"))
        )
    with resume_run(single) as run:
        # Candidate branches get a new root with the same content and no inherited parent.
        new_root = run._kernel.snapshots.load(run.root_id)
        assert new_root.files["solver.py"].content == b"def solve():\n    return 2\n"
        assert new_root.parent_id is None
        run_through_first_selection(run)
        choice = decode(run._kernel.journal.get("attempt-0-selection:select")["value"])
        assert set(choice.parent_ids) == {run.root_id}
        assert run._kernel.journal.get("round-0:plan")["versions"] == [run.root_id]


class AlternateBenchmark(Benchmark):
    grader_id = "recipe-test-alternate-grader"

    def grade(self, task, output, *, timeout):
        result = super().grade(task, output, timeout=timeout)
        result["scores"]["score"] += 10
        return result


class VersionedBenchmark(Benchmark):
    def __init__(self):

        self.revision = os.environ.get("CORSI_TEST_GRADER_REVISION")
        if self.revision == "changed-conditions":
            self.grader_id += "-new-protocol"

    def grade(self, task, output, *, timeout):
        if self.revision == "compatible-upgrade":
            return dict(scores={"score": float(output["payload"])}, artifacts=[])
        return super().grade(task, output, timeout=timeout)

    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        prepared["conditions"]["grader_id"] = cls().grader_id
        return prepared

    @classmethod
    def create(cls, prepared, context):
        instance = super().create(prepared, context)
        if instance.grader_id != prepared["conditions"]["grader_id"]:
            raise ValueError("Grader no longer consumes these prepared resources")
        return instance


class VersionedTarget(Target):
    @property
    def allow_failure_scores(self):

        return os.environ.get("CORSI_TEST_GRADER_REVISION") == "changed-target"


class TreeScoreTarget(Target):
    def execute(self, snapshot_id, task, *, timeout):
        import re

        from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

        snapshots = SnapshotStore(self.runtime["directory"], FileRules(lambda _: True, "tree-test"))
        solver = snapshots.load(snapshot_id).files["solver.py"]
        score = int(re.search(rb"return (\d+)", solver).group(1))
        return dict(status="completed", output=score, elapsed=0.01)


class TreeJointDiagnosis:
    joint_parents = True
    provided_plan_formats = ("joint-diagnosis-v1",)

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    def run(self, request, ctx):
        del ctx
        return self.diagnose(request.parent, request.rollout, joint_branches=request.joint_branches)

    def diagnose(self, parent, rollout, ctx=None, *, joint_branches=()):
        del rollout, ctx
        from corsi.contracts.models import DiagnosisReport

        comparison = "Compare each parent's public Train report"
        directions = [
            dict(
                branch_slot=row["branch_slot"],
                parent_snapshot_id=row["parent"],
                direction=f"Explore slot {row['branch_slot']}",
                rationale="Different solver alternatives",
                verification_plan="Score solver",
            )
            for row in joint_branches
        ]
        return DiagnosisReport(
            parent.snapshot_id,
            comparison,
            plan=json.dumps(
                dict(format="joint-diagnosis-v1", comparison=comparison, directions=directions),
            ),
        )


class EditSelectedSlot:
    def __init__(self, attempt):
        self.attempt = attempt

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {}, ("attempt",))

    def optimize(self, candidate, diagnosis, ctx):
        if ctx.call_id.split(":", 1)[0] == self.attempt:
            candidate.write_bytes("solver.py", b"def solve():\n    return 2\n")


class AllowRepeatedSnapshots:
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    def check(self, parent, candidate, diff, rollout, ctx):
        from corsi.orchestration.operator.filter.resource_guard import check_syntax

        return check_syntax(parent, candidate, diff, required_entries={"solver.py": True})
