# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import json
import sys
from pathlib import Path

import pytest
import yaml

from corsi.contracts.models import ArtifactRef
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.checkpoint.branch import create as create_branch
from corsi.kernel.dispatch.worker import decode
from corsi.kernel.recipe import normalize_recipe
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.report.publication import summarize
from corsi.report.reporting import read_report
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT
from tests.support.recipe_components import Target as BaseTarget
from tests.system_tests.algorithm.ahe.two_train_tasks import Benchmark

pytestmark = pytest.mark.replay_e2e


class RoundCommitted(Exception):
    pass


class ActivationSaved(Exception):
    pass


class DiagnosisSaved(Exception):
    pass


class FirstEditSaved(Exception):
    pass


def ahe_recipe(config, tmp_path, editor_source):
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/ahe/recipe.yaml").read_text())
    config["orchestrator"] = overlay["orchestrator"]
    config["orchestrator"]["config"].update(target_score=1, use_debugger=False)
    config["loop"]["max_attempts"] = 3
    config["target"]["adapter"] = dict(module=__name__, name="RecoveryTarget")
    config["evaluation"]["benchmark"]["module"] = "tests.system_tests.algorithm.ahe.two_train_tasks"
    editor = tmp_path / "edit.py"
    editor.write_text(editor_source, encoding="utf-8")
    config["orchestrator"]["operators"]["optimize"]["config"]["agent"] = dict(
        backend="command",
        command=sys.executable,
        args=[str(editor), "{workspace}", "{prompt_file}", str(tmp_path / "agent.jsonl")],
    )
    return normalize_recipe(config, base_dir=tmp_path)


@pytest.mark.usefixtures("direct_evaluation")
def test_ahe_publishes_round_after_saved_activation(recipe_config, tmp_path, monkeypatch):
    directory = tmp_path / "run"
    recipe = ahe_recipe(
        recipe_config,
        tmp_path,
        r"""import json
import sys
from pathlib import Path

workspace, _prompt, log = map(Path, sys.argv[1:])
step = len(log.read_text().splitlines()) if log.exists() else 0
assert step < 2, "The fixture only permits the two original edits"
with log.open("a") as stream:
    print(step, file=stream)
(workspace / "solver.py").write_text("def solve():\n    return 3\n")
manifest = dict(
    failure_evidence=["train-0 trace"],
    root_cause="missing strategy",
    targeted_fix="general fix",
    changes=[dict(path="other.py" if step == 0 else "solver.py",
                  fix_tasks=["train-0"], risk_tasks=["train-1"])],
)
print("<MANIFEST>" + json.dumps(manifest) + "</MANIFEST>")
""",
    )
    edit_log = tmp_path / "agent.jsonl"
    target_log = directory / "target-calls.jsonl"
    with create_run(recipe, run_dir=directory) as run:

        def stop_after_gate(label):
            if label == "call:committed" and run._kernel.journal.get("call:attempt-1:gate:terminal"):
                raise RoundCommitted

        run._kernel.checkpoint = stop_after_gate
        with pytest.raises(RoundCommitted):
            run.run()
        archive = run._kernel.archive
        mismatch = archive.get("attempt-0:terminal")
        assert mismatch["event"]["reason"] == "AHE manifest paths differ from actual diff"
        assert archive.get("attempt-1:activate") is None
        diagnosed = OrchestrationRuntime(run._kernel).artifact(
            "attempt-1:diagnose",
            "ahe-evidence",
            required=True,
        )
        assert diagnosed["declined_edits"] == [
            {"step": 0, "problem": mismatch["event"]["reason"]},
        ]
        committed_gate = run._kernel.journal.get("call:attempt-1:gate:terminal")
    gate_prefix = {path: path.read_bytes() for path in (edit_log, target_log)}

    with resume_run(directory) as run:

        def stop_after_activation(label):
            if label == "ahe:activated":
                raise ActivationSaved

        run._kernel.checkpoint = stop_after_activation
        with pytest.raises(ActivationSaved):
            run.run()
        kernel = run._kernel
        journal, archive = kernel.journal, kernel.archive
        root, run_id = run.root_id, run.run_id
        assert archive.get("checkpoint:round:1") is not None
        assert archive.get("checkpoint:round:2") is None
        assert not (directory / "checkpoints/round-2.json").exists()
        assert journal.get("ahe:step:1") is None

        rejected = archive.get("attempt-0:terminal")
        assert rejected == mismatch
        assert rejected["event"]["status"] == "rejected_filter"
        assert rejected["event"]["reason"] == "AHE manifest paths differ from actual diff"
        assert not archive.evaluation("attempt-0:candidate-train")

        edit = decode(journal.get("attempt-1:optimize")["value"])[0]
        inputs = decode(journal.get("call:attempt-1:optimize:identity")["input"])
        assert inputs["ctx"].config["run_id"] == run_id
        assert inputs["parent"] == root
        candidate = kernel.snapshots.load(edit)
        # Both edits write the same bytes. Only the second declares the actual path.
        assert candidate.parent_id == root
        assert {path: file.content for path, file in candidate.files.items()} == {
            "solver.py": b"def solve():\n    return 3\n",
        }
        filter_input = decode(journal.get("call:attempt-1:filter:identity")["input"])
        assert filter_input["artifacts"]["stage_notes.manifest"] == ArtifactRef("attempt-1:optimize", "ahe-manifest")
        assert journal.get("attempt-1:filter:start:0") is None
        assert filter_input["declared_paths"] == ["solver.py"]
        parent_snap = kernel.snapshots.load(root)
        assert filter_input["candidate_values"] == {p: f.content for p, f in candidate.files.items()}
        assert {p: f.content for p, f in parent_snap.files.items()} in filter_input["reference_values"]
        assert run.version_state()["current_version"] == edit
        assert run.version_state()["selected_version"] is None
        activation = archive.get("attempt-1:activate")
        retained = archive.get("attempt-1:terminal")
        assert retained["event"]["status"] == "updated"

        runtime = OrchestrationRuntime(kernel)
        manifest = runtime.artifact("attempt-1:optimize", "ahe-manifest", required=True)
        attribution = runtime.artifact("attempt-1:gate", "ahe-attribution", required=True)
        assert manifest["changes"] == [
            {"path": "solver.py", "predicted_fix_tasks": ["train-0"], "risk_tasks": ["train-1"]},
        ]
        assert attribution["changes"][0]["verdict"] == "MIXED"
        assert attribution["tasks"] == {
            "train-0": {"before": 0, "after": 1, "delta": 1, "flip": "fail_to_pass"},
            "train-1": {"before": 1, "after": 0, "delta": -1, "flip": "pass_to_fail"},
        }
        gate_terminal = journal.get("call:attempt-1:gate:terminal")
        assert gate_terminal == committed_gate and gate_terminal["status"] == "completed"

    prefix = {path: path.read_bytes() for path in (edit_log, target_log)}
    assert prefix == gate_prefix
    assert prefix[edit_log].splitlines() == [b"0", b"1"]
    calls = [json.loads(line) for line in prefix[target_log].splitlines()]
    assert [(row["snapshot"], row["split"], row["score"]) for row in calls] == [
        (root, "train", 0),
        (root, "train", 1),
        (edit, "train", 1),
        (edit, "train", 0),
    ]

    with resume_run(directory) as run:
        journal, archive = run._kernel.journal, run._kernel.archive
        write_event = journal.event

        def stop_after_round(record_id, kind, **fields):
            saved = write_event(record_id, kind, **fields)
            if record_id == "checkpoint:round:2" and kind == "checkpoint_committed":
                raise RoundCommitted
            return saved

        monkeypatch.setattr(journal, "event", stop_after_round)
        with pytest.raises(RoundCommitted):
            run.run()

        assert [row["event"]["metadata"]["checkpoint_id"] for row in archive.query(kind="checkpoint_committed")] == [
            "round:1",
            "round:2",
        ]
        assert archive.get("attempt-0:terminal") == rejected
        assert archive.get("attempt-1:terminal") == retained
        assert archive.get("attempt-1:activate") == activation
        assert journal.get("call:attempt-1:gate:terminal") == gate_terminal
        assert archive.get("attempt-2:start") is None
        from corsi.kernel.checkpoint.binding import checkpoint_for

        checkpoint_manifest = json.loads((directory / "checkpoints/round-2.json").read_text())
        payload = json.loads((directory / "checkpoints/round-2.state.json").read_text())
        state = checkpoint_for("ahe").load(payload, checkpoint_manifest["algorithm"]["state_version"])
        saved = journal.get("ahe:step:1")
        assert state["current"] == saved["current_version"] == edit
        assert state["report"] == saved["evaluation_id"] == "attempt-1:candidate-train"
        assert (
            state["previous"]
            == saved["previous"]
            == {
                "optimize_call": "attempt-1:optimize",
                "gate_call": "attempt-1:gate",
                "rollback_sources": {
                    "solver.py": {"existed": True, "content": "def solve():\n    return 1\n"},
                },
            }
        )
        assert (
            state["declined"]
            == saved["declined"]
            == [
                {"step": 0, "problem": "AHE manifest paths differ from actual diff"},
            ]
        )
        assert set(state["evidence"]) == {
            "attempt-1:optimize/ahe-manifest",
            "attempt-1:gate/ahe-attribution",
        }
        assert state["evidence"]["attempt-1:gate/ahe-attribution"] == dict(
            stage="gate", train_feedback=True, value=attribution
        )
        assert state["evidence"]["attempt-1:optimize/ahe-manifest"] == dict(
            stage="optimize", train_feedback=False, value=manifest
        )
        assert run.version_state()["selected_version"] is None
        assert journal.get("call:attempt-2:optimize:identity") is None

    report = read_report(directory)
    assert len(report["attempts"]) == 2
    assert len(report["evaluations"]) == 2
    assert report["call_artifacts"]["attempt-1:gate"]
    assert all(path.read_bytes() == content for path, content in prefix.items())

    branch = tmp_path / "branch"
    origin = dict(source_run_id=run_id, checkpoint_id="round:2")
    imported = create_branch(directory, branch, selection=origin)
    assert imported["branched_from"] == origin and imported["start_round"] == 3
    assert imported["inherit"]["evaluations"] == ["ahe:baseline", "attempt-1:candidate-train"]
    moved = directory.rename(tmp_path / "moved-source")
    (tmp_path / "seed").rename(tmp_path / "moved-seed")
    with resume_run(branch) as run:

        def stop_after_diagnosis(label):
            if label == "diagnose:saved":
                raise DiagnosisSaved

        run._kernel.checkpoint = stop_after_diagnosis
        with pytest.raises(DiagnosisSaved):
            run.run()
        journal = run._kernel.journal
        key = "attempt-2:diagnose"
        identity = decode(journal.get(f"call:{key}:identity")["input"])
        assert identity["artifacts"] == {
            "stage_notes.previous_manifest": ArtifactRef("attempt-1:optimize", "ahe-manifest"),
            "stage_notes.previous_attribution": ArtifactRef("attempt-1:gate", "ahe-attribution"),
        }
        assert identity["report"]["evaluation_id"] == "attempt-1:candidate-train"
        assert identity["report"]["snapshot_id"] == edit
        diagnosis = decode(journal.get(key)["value"])
        assert diagnosis.parent_snapshot_id == edit
        evidence = OrchestrationRuntime(run._kernel).artifact(key, "ahe-evidence", required=True)
        assert evidence["previous_change_evaluation"] == dict(
            attribution,
            manifest=manifest,
            rollback_sources=saved["previous"]["rollback_sources"],
        )
        assert evidence["declined_edits"] == saved["declined"]
        summary = json.loads(diagnosis.summary)
        assert summary["previous_change_evaluation"] == evidence["previous_change_evaluation"]
        assert summary["declined_edits"] == evidence["declined_edits"]
        assert journal.get("call:attempt-1:optimize:identity") is None
        assert journal.get("call:attempt-1:gate:identity") is None
        assert journal.get("call:attempt-2:diagnose:terminal") is None
        assert journal.get("call:attempt-2:optimize:identity") is None

    assert not (branch / "target-calls.jsonl").exists()
    assert (moved / target_log.name).read_bytes() == prefix[target_log]
    assert edit_log.read_bytes() == prefix[edit_log]


@pytest.mark.usefixtures("direct_evaluation")
def test_ahe_malformed_manifest_reaches_next_diagnosis(recipe_config, tmp_path):
    recipe = ahe_recipe(
        recipe_config,
        tmp_path,
        r"""import json
import sys
from pathlib import Path

workspace, prompt, log = map(Path, sys.argv[1:])
with log.with_suffix(".calls").open("a") as calls:
    calls.write("edit\n")
if log.exists():
    assert log.read_text() == "malformed delivery\n"
    log.with_suffix(".prompt").write_text(prompt.read_text())
    (workspace / "solver.py").write_text("def solve():\n    return 3\n")
    manifest = dict(
        failure_evidence=["train-0 trace"], root_cause="missing strategy",
        targeted_fix="general fix",
        changes=[dict(path="solver.py", fix_tasks=["train-0"], risk_tasks=["train-1"])],
    )
    print("<MANIFEST>" + json.dumps(manifest) + "</MANIFEST>")
else:
    (workspace / "solver.py").write_text("def solve():\n    return 99\n")
    log.write_text("malformed delivery\n")
    print("<MANIFEST>invalid JSON</MANIFEST>")
""",
    )
    directory = tmp_path / "run"
    diagnosis = "attempt-1:diagnose"
    reason = "manifest is not valid JSON"
    with create_run(recipe, run_dir=directory) as run:

        def stop_at_first_edit(label):
            if label == "optimize:saved" and run._kernel.journal.get("attempt-0:optimize") is not None:
                raise FirstEditSaved

        run._kernel.checkpoint = stop_at_first_edit
        with pytest.raises(FirstEditSaved):
            run.run()
        saved = run._kernel.journal.get("attempt-0:optimize")
        assert OrchestrationRuntime(run._kernel).artifact(
            "attempt-0:optimize",
            "ahe-declined",
            required=True,
        ) == {"problem": reason}
        assert run._kernel.journal.get("call:attempt-1:diagnose:identity") is None
    assert (tmp_path / "agent.calls").read_text().splitlines() == ["edit"]

    with resume_run(directory) as run:
        kernel = run._kernel
        journal = kernel.journal

        def observe_edit_then_stop_at_activation(label):
            if label == "optimize:saved" and journal.get("attempt-1:optimize") is not None:
                assert journal.get("call:attempt-1:filter:identity") is None
                assert run.version_state()["current_version"] == run.root_id
                assert [node["snapshot_id"] for node in run.candidates() if node.get("snapshot_id")] == [run.root_id]
                assert len((directory / "target-calls.jsonl").read_text().splitlines()) == 2
            if label == "ahe:activated":
                raise ActivationSaved

        kernel.checkpoint = observe_edit_then_stop_at_activation
        with pytest.raises(ActivationSaved):
            run.run()
        assert journal.get("attempt-0:optimize") == saved

        runtime = OrchestrationRuntime(kernel)
        assert runtime.artifact("attempt-0:optimize", "ahe-declined", required=True) == {
            "problem": reason,
        }
        terminal = kernel.archive.get("attempt-0:terminal")["event"]
        assert (terminal["status"], terminal["reason"]) == ("no_change", reason)
        assert terminal["parent"]["snapshot_id"] == run.root_id
        assert journal.get("call:attempt-0:filter:identity") is None
        assert not kernel.archive.evaluation("attempt-0:candidate-train")
        evidence = runtime.artifact(diagnosis, "ahe-evidence", required=True)
        declined = [{"step": 0, "problem": reason}]
        assert evidence["declined_edits"] == declined
        result = decode(journal.get(diagnosis)["value"])
        assert result.parent_snapshot_id == run.root_id
        assert json.loads(result.summary)["declined_edits"] == declined
        activation = kernel.archive.get("attempt-1:activate")
        current = run.version_state()["current_version"]
        assert journal.get("ahe:step:1") is None
        assert activation is not None and current != run.root_id

    assert (tmp_path / "agent.jsonl").read_text() == "malformed delivery\n"
    assert (tmp_path / "agent.calls").read_text().splitlines() == ["edit", "edit"]
    assert reason in (tmp_path / "agent.prompt").read_text()
    assert len((directory / "target-calls.jsonl").read_text().splitlines()) == 4

    editor_calls = (tmp_path / "agent.calls").read_bytes()
    target_calls = (directory / "target-calls.jsonl").read_bytes()
    assert editor_calls.splitlines() == [b"edit", b"edit"]
    with resume_run(directory) as run:
        kernel = run._kernel
        key = "attempt-2:diagnose"

        def stop_at_diagnosis(label):
            if label == "diagnose:saved" and kernel.journal.get(key) is not None:
                raise DiagnosisSaved

        kernel.checkpoint = stop_at_diagnosis
        with pytest.raises(DiagnosisSaved):
            run.run()
        assert kernel.archive.get("attempt-1:activate") == activation
        assert kernel.journal.get("ahe:step:1")["current_version"] == current
        result = decode(kernel.journal.get(key)["value"])
        assert result.parent_snapshot_id == current
        evidence = OrchestrationRuntime(kernel).artifact(key, "ahe-evidence", required=True)
        assert evidence["declined_edits"] == json.loads(result.summary)["declined_edits"] == declined
        assert kernel.journal.get("call:attempt-2:optimize:identity") is None
    assert (tmp_path / "agent.calls").read_bytes() == editor_calls
    assert (directory / "target-calls.jsonl").read_bytes() == target_calls


class RecoveryTarget(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        text = (
            SnapshotStore(directory, FileRules(lambda _: True, "test"))
            .load(snapshot_id)
            .files["solver.py"]
            .content.decode()
        )
        if not (task.split == "train"):
            raise AssertionError("AHE must never score Gate or Test")
        score = int(("return 1" not in text) if task.task_id == "train-0" else "return 3" not in text)
        with (directory / "target-calls.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(snapshot=snapshot_id, split=task.split, score=score)) + "\n")
        return dict(status="completed", output=score, elapsed=0.01)


@pytest.mark.usefixtures("direct_evaluation")
@pytest.mark.parametrize(
    "direction,baseline,candidate",
    [
        ("maximize", 1, 2),
        ("minimize", 2, 1),
    ],
)
def test_ahe_selects_committed_candidate_on_validation(
    recipe_config,
    tmp_path,
    direction,
    baseline,
    candidate,
):
    config = recipe_config
    maximize = direction == "maximize"
    target_score = 1.1 if maximize else 0.4
    source = tmp_path / config["target"]["source"]
    (source / "solver.py").write_text(f"def solve():\n    return {baseline}\n")
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/ahe/recipe.yaml").read_text())
    config["orchestrator"] = overlay["orchestrator"]
    config["orchestrator"]["config"].update(
        target_score=target_score, use_debugger=False, select_on_validation=True
    )
    config["loop"]["max_attempts"] = 1
    config["target"]["adapter"] = dict(module=__name__, name="ValidationTarget")
    config["evaluation"]["benchmark"].update(module=__name__, name="Benchmark" if maximize else "MinimizeBenchmark")
    manifest = dict(
        failure_evidence=["Train feedback"],
        root_cause="Existing rule",
        targeted_fix="New rule",
        changes=[dict(path="solver.py", fix_tasks=["train-0"], risk_tasks=[])],
    )
    script = tmp_path / "edit.py"
    solver_text = f"def solve():\n    return {candidate}\n"
    script.write_text(
        "from pathlib import Path\nimport sys\n"
        f"(Path(sys.argv[1]) / 'solver.py').write_text({solver_text!r})\n"
        f"print({'<MANIFEST>' + json.dumps(manifest) + '</MANIFEST>'!r})\n"
    )
    config["orchestrator"]["operators"]["optimize"]["config"]["agent"] = dict(
        backend="command",
        command=sys.executable,
        args=[str(script), "{workspace}", "{prompt_file}"],
    )
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        root_id = run.root_id
        candidate_id = run.version_state()["current_version"]
        assert result["reason"] == "max_steps"
        assert result["selected_version"] == root_id
        assert candidate_id != root_id
        selection = run._kernel.journal.get("ahe:validation-selection")
        assert selection["selected_version"] == root_id
        assert len(selection["ranking"]) == 2
    report = read_report(directory)
    assert "ahe" not in report
    assert report["selected_version"] == root_id
    (attempt,) = report["attempts"]
    assert attempt["attempt_id"] == "attempt-0"
    assert attempt["terminal"]["event"]["status"] == "updated"
    nodes = {node["node_id"]: node for node in report["evolution_tree"]["nodes"]}
    assert nodes["root"]["snapshot_id"] == root_id
    assert nodes["attempt-0"]["snapshot_id"] == candidate_id
    assert nodes["attempt-0"]["parent_snapshot_id"] == root_id
    root_validation = "ahe:validation:root"
    candidate_validation = f"ahe:validation:{candidate_id}"
    assert {row["evaluation_id"]: row["snapshot_id"] for row in report["evaluations"]} == {
        "ahe:baseline": root_id,
        "attempt-0:candidate-train": candidate_id,
        root_validation: root_id,
        candidate_validation: candidate_id,
    }
    assert len((directory / "target-calls.jsonl").read_text().splitlines()) == 4
    assert report["call_artifacts"]["attempt-0:gate"]

    summary = summarize(directory)
    assert summary["report_error"] is None
    published = json.loads((directory / "reports/report.json").read_text(encoding="utf-8"))
    assert "ahe" not in published
    assert published["selected_version"] == root_id
    evidence = json.loads((directory / "reports/evolution.json").read_text(encoding="utf-8"))["evidence"]
    assert set(evidence) == {"train_attribution", "validation_ranking"}
    (attribution,) = evidence["train_attribution"]
    assert attribution["attempt_id"] == "attempt-0"
    assert attribution["predicted_fixes"] == ["train-0"]
    assert attribution["prediction_hits"] == (["train-0"] if maximize else [])
    assert attribution["undeclared_regressions"] == ([] if maximize else ["train-0"])
    assert [change["path"] for change in attribution["changes"]] == ["solver.py"]
    assert evidence["validation_ranking"] == dict(
        metric="score",
        ranking=[
            dict(snapshot_id=root_id, evaluation_id=root_validation, score=1),
            dict(snapshot_id=candidate_id, evaluation_id=candidate_validation, score=1),
        ],
        incomplete=[],
    )
    markdown = Path(summary["readme"]).read_text(encoding="utf-8")
    assert "### Train 归因" in markdown
    assert "### Validation 选版证据" in markdown
    assert root_validation in markdown and candidate_validation in markdown
    assert "## AHE 搜索与选版" not in markdown


@pytest.mark.usefixtures("direct_evaluation")
@pytest.mark.parametrize(
    "changes,source_guard",
    [
        ([], True),
        ([{"path": "other.py"}], True),
        ([], False),
        ([{"path": "other.py"}], False),
    ],
    ids=["empty-source-guard", "wrong-path-source-guard", "empty-resource-guard", "wrong-path-resource-guard"],
)
def test_ahe_rejects_manifest_mismatch_before_candidate_train(recipe_config, tmp_path, changes, source_guard):
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/ahe/recipe.yaml").read_text())
    recipe_config["orchestrator"] = orchestrator = overlay["orchestrator"]
    orchestrator["config"].update(target_score=2.0, use_debugger=False)
    recipe_config["loop"]["max_attempts"] = 1
    orchestrator["operators"]["filter"] = (
        dict(
            module="corsi.algorithm.ahe.swebench.operators.filter.jiuwenswarm_source_prompt_guard",
            name="JiuwenSourcePromptGuard",
            config=dict(prompt_source=dict(path="solver.py", symbols=["solve"])),
        )
        if source_guard
        else dict(use="resource_guard")
    )
    recipe_config["target"]["adapter"] = dict(module=__name__, name="RecoveryTarget")
    recipe_config["evaluation"]["benchmark"].update(module=__name__, name="Benchmark")
    manifest = dict(
        failure_evidence=["Train feedback"],
        root_cause="Existing rule",
        targeted_fix="New rule",
        changes=changes,
    )
    script = tmp_path / "edit.py"
    script.write_text(
        "from pathlib import Path\nimport sys\n"
        "(Path(sys.argv[1]) / 'solver.py').write_text('def solve():\\n    return 2\\n')\n"
        f"print({json.dumps(manifest)!r})\n"
    )
    orchestrator["operators"]["optimize"]["config"]["agent"] = dict(
        backend="command",
        command=sys.executable,
        args=[str(script), "{workspace}", "{prompt_file}"],
    )
    directory = tmp_path / "run"
    with create_run(normalize_recipe(recipe_config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        (rejected,) = run.candidates(status="rejected_filter")
        assert rejected["snapshot_id"] != run.root_id
        assert result["selected_version"] == run.root_id
    report = read_report(directory)
    assert [row["evaluation_id"] for row in report["evaluations"]] == ["ahe:baseline"]
    assert len((directory / "target-calls.jsonl").read_text().splitlines()) == 2


@pytest.mark.usefixtures("local_component_checks")
def test_ahe_recovers_final_candidate_validation_before_selecting(recipe_config, tmp_path):
    from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder

    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/ahe/recipe.yaml").read_text())
    recipe_config["orchestrator"] = orchestrator = overlay["orchestrator"]
    orchestrator["config"].update(
        target_score=2.0,
        use_debugger=False,
        select_on_validation=True,
    )
    recipe_config["loop"]["max_attempts"] = 2
    recipe_config["target"]["adapter"] = dict(module=__name__, name="RecoveryValidationTarget")
    recipe_config["evaluation"]["benchmark"].update(module=__name__, name="RecoveryValidationBenchmark")
    manifest = dict(
        failure_evidence=["Train feedback"],
        root_cause="Existing rule",
        targeted_fix="New rule",
        changes=[dict(path="solver.py", fix_tasks=[], risk_tasks=[])],
    )
    script = tmp_path / "edit.py"
    script.write_text(
        "from pathlib import Path\nimport sys\n"
        "path = Path(sys.argv[1]) / 'solver.py'\n"
        "value = int(path.read_text().split('return ')[-1]) + 1\n"
        "path.write_text(f'def solve():\\n    return {value}\\n')\n"
        f"print({json.dumps(manifest)!r})\n"
    )
    orchestrator["operators"]["optimize"]["config"]["agent"] = dict(
        backend="command",
        command=sys.executable,
        args=[str(script), "{workspace}", "{prompt_file}"],
    )
    directory = tmp_path / "run"
    train_calls = directory / "target-calls.jsonl"
    validation_calls = directory / "validation-calls.jsonl"
    with create_run(normalize_recipe(recipe_config, base_dir=tmp_path), run_dir=directory) as run:
        with pytest.raises(RuntimeError, match="facility failed: ahe:validation:"):
            run.run()
        archive = run._kernel.archive
        root = run.root_id
        first, next_candidate = [row["snapshot_id"] for row in run.candidates(status="updated")]
        assert run.version_state()["selected_version"] is None
        assert run._kernel.journal.get("ahe:validation-selection") is None
        root_id = "ahe:validation:root"
        source = f"ahe:validation:{first}"
        destination = f"{source}:recovery:1"
        other_id = f"ahe:validation:{next_candidate}"
        root_event = archive.evaluation(root_id)
        source_event = archive.evaluation(source)
        assert root_event["event"]["metadata"]["complete"] is True
        assert archive.evaluation(other_id) is None
        original = EvaluationRecorder(archive).load(source)
        assert [i["status"] for i in original[-1]["report"]["items"]] == ["graded", "error"]
    before_validation = validation_calls.read_text().splitlines()
    before_train = train_calls.read_bytes()
    assert [json.loads(line) for line in before_validation] == [
        [root, "val-0"],
        [root, "val-1"],
        [first, "val-0"],
        [first, "val-1"],
    ]

    with resume_run(directory) as run:
        with pytest.raises(ValueError, match="committed incomplete AHE selection evaluation"):
            run.run(recover_ahe_validation=(root_id, f"{root_id}:recovery:1"))
        assert validation_calls.read_text().splitlines() == before_validation
        assert run._kernel.archive.evaluation(f"{root_id}:recovery:1") is None
    (directory / "allow-validation-retry").touch()

    with resume_run(directory) as run:
        result = run.run(recover_ahe_validation=(source, destination))
        archive = run._kernel.archive
        assert result["reason"] == "max_steps"
        assert result["selected_version"] == first
        recovered = EvaluationRecorder(archive).load(destination)[-1]["report"]
        assert recovered["complete"] and recovered["recovered_from"] == source
        assert recovered["items"][0] == original[-1]["report"]["items"][0]
        assert recovered["conditions"] == original[-1]["report"]["conditions"]
        assert archive.evaluation(destination)["event"]["metadata"]["recovered_from"] == source
        assert archive.evaluation(root_id) == root_event
        assert archive.evaluation(source) == source_event
        assert EvaluationRecorder(archive).load(source) == original
        selection = run._kernel.journal.get("ahe:validation-selection")
        assert [row["evaluation_id"] for row in selection["ranking"]] == [destination, other_id, root_id]
        assert selection["incomplete"] == []
    assert train_calls.read_bytes() == before_train
    assert [json.loads(line) for line in validation_calls.read_text().splitlines()[len(before_validation) :]] == [
        [first, "val-1"],
        [next_candidate, "val-0"],
        [next_candidate, "val-1"],
    ]
    before = validation_calls.read_bytes()
    with resume_run(directory) as run:
        assert run.run() == result
    assert validation_calls.read_bytes() == before


@pytest.mark.usefixtures("direct_evaluation")
def test_ahe_does_not_select_when_recovered_validation_stays_incomplete(tmp_path, monkeypatch):
    from corsi.algorithm.ahe.orchestrator import _select_on_validation
    from corsi.contracts.benchmark import AdapterError, Task
    from corsi.contracts.models import FileState
    from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
    from corsi.kernel.evaluation.evaluator import Recovery
    from corsi.substrate.storage.snapshot_store import build_snapshot
    from tests.unit_tests.kernel.runtime_scenarios import Target as LocalTarget
    from tests.unit_tests.kernel.runtime_scenarios import make_kernel

    kernel, root = make_kernel(
        tmp_path,
        primary_metric="score",
        evaluation_options={"recovery": Recovery(max_retries=0)},
    )
    kernel.tasks += (Task("val-2", "val-2", "val", {"input": "val-2"}),)
    candidate = kernel.snapshots.save(build_snapshot({"main.py": FileState(b"# edit\n")}, parent=root))
    source = f"ahe:validation:{candidate.snapshot_id}"
    destination = f"{source}:recovery:1"
    execute = LocalTarget.execute
    calls = []

    def target(self, snapshot_id, task, *, timeout):
        calls.append((snapshot_id, task.task_id))
        if snapshot_id == candidate.snapshot_id and task.task_id == "val-2":
            raise AdapterError("Retryable Validation timeout", retryable=True)
        result = execute(self, snapshot_id, task, timeout=timeout)
        result["token_usage"]["complete"] = True
        return result

    monkeypatch.setattr(LocalTarget, "requires_usage", True, raising=False)
    monkeypatch.setattr(LocalTarget, "execute", target)
    original = kernel.evaluate(source, candidate.snapshot_id, "val")
    assert not original["complete"] and original["valid"] == 1
    kernel.journal.put(
        f"ahe-validation-recovery:{source}",
        dict(
            destination=destination,
            snapshot_id=candidate.snapshot_id,
        ),
    )
    with pytest.raises(RuntimeError, match="AHE Validation recovery is incomplete"):
        _select_on_validation(
            OrchestrationRuntime(kernel),
            [root.snapshot_id, candidate.snapshot_id],
            "score",
        )
    restored = EvaluationRecorder(kernel.archive).load(destination)[-1]["report"]
    assert not restored["complete"] and restored["items"][1]["failure_kind"] == "retry_exhausted"
    assert restored["items"][0] == original["items"][0]
    assert kernel.journal.get("ahe:validation-selection") is None
    assert kernel.archive.evaluation("test-audit") is None
    assert calls == [
        (candidate.snapshot_id, "val"),
        (candidate.snapshot_id, "val-2"),
        (root.snapshot_id, "val"),
        (root.snapshot_id, "val-2"),
        (candidate.snapshot_id, "val-2"),
    ]


class ValidationTarget(RecoveryTarget):
    def execute(self, snapshot_id, task, *, timeout):
        if task.split == "val":
            return dict(status="completed", output=1, elapsed=0.01)
        return super().execute(snapshot_id, task, timeout=timeout)


class RecoveryValidationTarget(RecoveryTarget):
    requires_usage = True

    def execute(self, snapshot_id, task, *, timeout):
        from corsi.contracts.benchmark import AdapterError

        usage = {"complete": True}
        if task.split != "val":
            return dict(super().execute(snapshot_id, task, timeout=timeout), token_usage=usage)
        directory = Path(self.runtime["directory"])
        snapshot = SnapshotStore(directory, FileRules(lambda _: True, "test")).load(snapshot_id)
        version = int(snapshot.files["solver.py"].content.decode().split("return ")[-1])
        with (directory / "validation-calls.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps([snapshot_id, task.task_id]) + "\n")
        if version == 2 and task.task_id == "val-1" and not (directory / "allow-validation-retry").exists():
            raise AdapterError("controlled Validation failure", fatal=True, facts={"token_usage": usage})
        score = int(version == 2 or (version == 3 and task.task_id == "val-0"))
        return dict(status="completed", output=score, elapsed=0.01, token_usage=usage)


class RecoveryValidationBenchmark(Benchmark):
    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        validation = next(row for row in prepared["tasks"] if row["split"] == "val")
        prepared["tasks"].remove(validation)
        prepared["tasks"].extend(
            dict(validation, task_id=f"val-{index}", content_id=f"validation-{index}") for index in range(2)
        )
        return prepared


class MinimizeBenchmark(Benchmark):
    failure_scores = {"score": 2}
    metrics = {"score": dict(Benchmark.metrics["score"], direction="minimize", zero_is_failure=False)}
