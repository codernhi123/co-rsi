# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline and online ACE consume committed reflection artifacts when reopened."""

import json
from collections import Counter
from pathlib import Path

import pytest
import yaml

from corsi.algorithm.ace.playbook import MARKER
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.dispatch.worker import decode
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from corsi.kernel.recipe import normalize_recipe
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT
from tests.system_tests.algorithm.ace.ace_recipe import ace_recipe

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("direct_evaluation")
def test_offline_ace_tallies_committed_reflection_and_reopens_without_calls(recipe_config, tmp_path):
    config = recipe_config
    fragment = yaml.safe_load((PROJECT / "corsi/algorithm/ace/recipe.yaml").read_text())
    path = "prompts/system.md"
    seed = tmp_path / "seed" / path
    seed.parent.mkdir(parents=True)
    original = "Keep interfaces" + MARKER + "[prob-00001] helpful=0 harmful=0 :: Check inputs\n"
    seed.write_text(original)
    config["target"]["include"] = [path]
    config["scope"]["editable"] = [path]
    config["target"]["adapter"] = dict(module="tests.support.instruction_scoring", name="Target")
    config["worker"]["client"] = dict(module="tests.support.instruction_playbook_worker", name="OfflineModel")
    config["orchestrator"] = fragment["orchestrator"]
    config["loop"].update(fragment["loop"], max_attempts=1)
    config["orchestrator"]["config"].update(max_reflection_rounds=1)
    recipe = normalize_recipe(config, base_dir=tmp_path)
    directory = tmp_path / "run"
    model_log = tmp_path / "model.jsonl"
    calls_log = directory / "target-calls.jsonl"

    reflect = "attempt-0-reflection-0:diagnose"
    tally = "attempt-0-tally:optimize"
    curate = "attempt-0-curate"
    with create_run(recipe, run_dir=directory) as run:
        root = run.root_id
        kernel = run._kernel

        def interrupt(label):
            if label == "call:committed" and kernel.journal.get(f"call:{reflect}:terminal"):
                raise InterruptedError("offline reflection committed")

        kernel.checkpoint = interrupt
        with pytest.raises(InterruptedError, match="offline reflection committed"):
            run.run()
        assert kernel.journal.get(f"call:{tally}:identity") is None
        saved_reflection = kernel.journal.get(f"call:{reflect}:terminal")
        assert saved_reflection["status"] == "completed"
        target_prefix = calls_log.read_bytes().splitlines()
        reflection_calls = model_log.read_bytes().splitlines()
        assert len(reflection_calls) == 1 and b"[ACE: reflect]" in reflection_calls[0]

    with resume_run(directory) as run:
        kernel = run._kernel

        def interrupt(label):
            if label == "ace:activated" and kernel.archive.get(f"{curate}:activate"):
                raise InterruptedError("offline curation activated")

        kernel.checkpoint = interrupt
        with pytest.raises(InterruptedError, match="offline curation activated"):
            run.run()
        assert run._kernel.archive.get(f"reused:{reflect}")
        assert run._kernel.journal.get(f"call:{reflect}:terminal") == saved_reflection
        inputs = decode(run._kernel.journal.get(f"call:{tally}:identity")["input"])
        assert inputs["parent"] == root
        assert inputs["diagnosis"].stage_notes["reflection"].call_key == reflect
        terminal = run._kernel.archive.get(f"{curate}:terminal")["event"]
        assert (terminal["status"], terminal["reason"]) == ("updated", "ACE curate")
        selected = terminal["candidate"]["snapshot_id"]
        assert run.version_state()["current_version"] == selected
        assert run.version_state()["selected_version"] is None
        response = OrchestrationRuntime(run._kernel).artifact(f"{curate}:optimize", "mutation-response", required=True)
        assert json.loads(response["content"])["operations"] == [
            dict(type="ADD", section="general", content="Check edge cases")
        ]

    activated_messages = model_log.read_bytes()
    activated_targets = calls_log.read_bytes().splitlines()
    with resume_run(directory) as run:
        result = run.run()
        assert result["selected_version"] == selected
        assert run._kernel.archive.get(f"{curate}:terminal")["event"] == terminal
    assert model_log.read_bytes() == activated_messages
    assert calls_log.read_bytes().splitlines()[: len(activated_targets)] == activated_targets
    store = SnapshotStore(directory, FileRules(lambda _: True, "method-test"))
    content = store.load(selected).files[path].content.decode()
    assert "Check edge cases" in content
    assert content.startswith("Keep interfaces" + MARKER)
    assert "helpful=1" in content

    messages = model_log.read_bytes().splitlines()
    assert messages[:1] == reflection_calls and len(messages) == 2
    assert b"[ACE: curate]" in messages[1]
    assert result["usage"]["known_tokens"] == 30 * len(messages)
    target_calls = calls_log.read_bytes().splitlines()
    assert target_calls[: len(target_prefix)] == target_prefix
    calls = [json.loads(line) for line in target_calls]
    expected_calls = {
        (root, "val"): 1,
        (root, "train"): 1,
        (selected, "val"): 1,
    }
    assert Counter((call["snapshot"], call["split"]) for call in calls) == expected_calls
    completed_logs = model_log.read_bytes(), calls_log.read_bytes()
    with resume_run(directory) as run:
        assert run.run() == result
    assert (model_log.read_bytes(), calls_log.read_bytes()) == completed_logs


@pytest.mark.usefixtures("direct_evaluation")
def test_online_ace_retries_train_with_committed_legacy_reflection(recipe_config, tmp_path, monkeypatch):
    key = "attempt-0-reflection-0:diagnose"
    next_key = "call:attempt-0-reflection-1:diagnose:terminal"
    curate = "attempt-0-curate"
    old_digest = "a" * 64
    write_artifact = Archive.write_json_artifact

    def write_legacy_identity(archive, relative, content):
        if (
            isinstance(content, dict)
            and content.get("stage") == "diagnose"
            and {"input", "implementation"} <= content.keys()
        ):
            content = dict(
                content,
                implementation=dict(
                    content["implementation"],
                    source_sha256=old_digest,
                ),
            )
        return write_artifact(archive, relative, content)

    directory = tmp_path / "run"
    config = ace_recipe(recipe_config, tmp_path, "online")
    config["worker"]["client"]["config"] = {"log": str(directory / "model.jsonl")}
    config["loop"]["max_attempts"] = 1
    config["orchestrator"]["config"].update(max_reflection_rounds=2)
    recipe = normalize_recipe(config, base_dir=tmp_path)

    with monkeypatch.context() as legacy:
        legacy.setattr(Archive, "write_json_artifact", write_legacy_identity)
        with create_run(recipe, run_dir=directory) as run:
            journal = run._kernel.journal

            def interrupt(label):
                if label == "call:committed" and journal.get(f"call:{key}:terminal"):
                    raise InterruptedError("first online reflection committed")

            run._kernel.checkpoint = interrupt
            with pytest.raises(InterruptedError, match="first online reflection committed"):
                run.run()
            assert journal.get(next_key) is None
            assert journal.get(f"call:{curate}:optimize:identity") is None
            assert EvaluationRecorder(run._kernel.archive).load("attempt-0-reflection-1:train") == []

            archive = run._kernel.archive
            saved = {}
            identity_id = f"runtime:call:{key}:identity"
            (identity_ref,) = archive.get(identity_id)["event"]["artifacts"]
            identity_path = directory / identity_ref["path"]
            assert json.loads(identity_path.read_bytes())["implementation"]["source_sha256"] == old_digest
            for record_id in (identity_id, f"{key}:call-result"):
                record = archive.get(record_id)["event"]
                for ref in record["artifacts"]:
                    path = directory / ref["path"]
                    saved[path] = path.read_bytes()

            previous_terminal = journal.get(f"call:{key}:terminal")
            assert previous_terminal["status"] == "completed"
            (reflection_path,) = (path for path in saved if path.name == "ace-reflection.json")
            first_reflection = json.loads(saved[reflection_path])["reflection"]
            assert first_reflection

    log = directory / "model.jsonl"
    target_log = directory / "target-calls.jsonl"
    previous = log.read_bytes().splitlines()
    previous_targets = target_log.read_bytes().splitlines()
    assert len(previous) == 1 and b"[ACE: reflect]" in previous[0]
    assert len(previous_targets) == 1 and json.loads(previous_targets[0])["score"] == 0
    with resume_run(directory) as run:
        archive, journal = run._kernel.archive, run._kernel.journal

        def checkpoint(label):
            if label == "ace:activated" and archive.get(f"{curate}:activate"):
                raise InterruptedError("first curation activated")

        run._kernel.checkpoint = checkpoint
        with pytest.raises(InterruptedError, match="first curation activated"):
            run.run()
        assert journal.get(f"call:{key}:terminal") == previous_terminal
        assert archive.get(f"reused:{key}") is not None
        assert journal.get(next_key)["status"] == "completed"
        root = run.root_id
        tally = archive.get("attempt-0-tally:activate")["event"]["snapshot"]["snapshot_id"]
        update = decode(journal.get(f"call:{curate}:optimize:identity")["input"])
        assert update["parent"] == tally
        assert update["diagnosis"].stage_notes["source_snapshot_id"] == root
        assert update["diagnosis"].stage_notes["reflection"].call_key == "attempt-0-reflection-1:diagnose"
        latest = run.version_state()["current_version"]
        assert run.version_state()["selected_version"] is None
        book = run._kernel.snapshots.load(latest).files["prompts/system.md"].content
        assert b"helpful=1" in book and b"lesson-1" in book
        original, retry = [
            EvaluationRecorder(archive).load(f"attempt-0-reflection-{step}:train")[-1]["report"]["conditions"]
            for step in (0, 1)
        ]
        assert retry["tasks"] == original["tasks"]
        assert retry["execution_inputs"][0][0] == original["tasks"][0][0]
        assert "execution_inputs" not in original

    assert all(path.read_bytes() == content for path, content in saved.items())
    messages = log.read_bytes().splitlines()
    assert messages[:1] == previous and len(messages) == 3
    assert b"[ACE: reflect]" in messages[1]
    evidence = json.loads(json.loads(messages[1])[1]["content"])["evidence"]
    (item,) = json.loads(evidence)
    assert item["task_id"] == "train-0"
    assert item["input"]["prompt"] == (f"REFLECTION FROM THE PREVIOUS ATTEMPT:\n{first_reflection}\nQuestion 0")
    assert b"[ACE: curate]" in messages[2]
    curation = json.loads(json.loads(messages[2])[1]["content"])
    assert curation["evidence"] == evidence
    assert "helpful=1" in curation["playbook"]
    assert messages.count(previous[0]) == 1
    assert target_log.read_bytes().splitlines() == previous_targets + [
        json.dumps(dict(snapshot=root, split="train", score=1)).encode(),
    ]

    from corsi.algorithm.ace import playbook

    original_source = Path(playbook.__file__).read_bytes()
    changed_source = tmp_path / "changed_playbook.py"
    changed_source.write_bytes(original_source + b"\n# Source changed after activation\n")
    monkeypatch.setattr(playbook, "__file__", str(changed_source))
    activated_targets = target_log.read_bytes()
    with resume_run(directory) as run:
        result = run.run()
        assert result["selected_version"] == latest
        assert run.version_state()["current_version"] == latest
        assert run._kernel.journal.get(f"call:{key}:terminal") == previous_terminal
    assert log.read_bytes().splitlines() == messages
    assert target_log.read_bytes() == activated_targets
    assert all(path.read_bytes() == content for path, content in saved.items())
