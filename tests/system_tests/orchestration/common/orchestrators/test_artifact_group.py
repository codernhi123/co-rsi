# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One real Recipe: parallel persistent roles, frozen comparisons, independent retention and
recovery."""

import json
import re
import time
from pathlib import Path

import pytest

from corsi.adapters.worker.continuous_session.manager import TURN_IDENTITY, read_json, write_json
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.substrate.configuration import fields
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.fixtures.continuous_session_driver import OfflineSessionDriver
from tests.unit_tests.adapters.worker.continuous_session.session_inputs import config as session_config
from tests.unit_tests.adapters.worker.continuous_session.session_inputs import (
    fixture_import_path as fixture_import_path,
)

pytestmark = pytest.mark.replay_e2e


class GroupInterrupted(Exception):
    pass


@pytest.mark.usefixtures("direct_evaluation", "fixture_import_path")
def test_group_uses_frozen_opponents_and_resumes_native_roles(tmp_path):
    seed = tmp_path / "seed"
    (seed / "agents").mkdir(parents=True)
    (seed / "context").mkdir()
    for name in "abc":
        (seed / f"agents/{name}.txt").write_text("5")
    (seed / "context/KNOWLEDGE.md").write_text("Offline task knowledge; rank is owned by the task.")
    (seed / "context/task.json").write_text(
        json.dumps(
            dict(
                num_agents=3,
                agents=[dict(id=name, objective="Role " + name, editable=[f"agents/{name}.txt"]) for name in "abc"],
            )
        )
    )
    session = dict(session_config(tmp_path)["session"], enabled=True)
    session.update(
        adapter=dict(module=__name__, name="Driver"),
        driver=dict(trace=str(tmp_path / "turns.jsonl"), env_names=["PYTHONPATH"]),
    )

    def ref(name):
        return dict(module=__name__, name=name)

    config = dict(
        name="group-offline",
        target=dict(source=str(seed), include=["agents/**", "context/**"], adapter=ref("Target")),
        scope=dict(editable=["agents/**"], readonly=["context/**"]),
        orchestrator=dict(
            use="artifact_group",
            config=dict(num_agents=3, optimization_workers=3, showcase=True),
            operators=dict(
                optimize=dict(
                    use="artifact_single_agent", config=dict(session=session, timeout=45)
                ),
                filter=dict(use="resource_guard"),
                gate=dict(
                    use="group_lexicographic",
                    config=dict(criteria=[dict(metric="{agent}.rank", direction="minimize")]),
                ),
            ),
        ),
        loop=dict(
            max_attempts=2,
            stage_timeout=90,
            max_retries=0,
            scheduling=dict(quotas=dict(search=dict(frontier=3), compute=dict(slots=6))),
        ),
        evaluation=dict(
            benchmark=ref("Benchmark"),
            primary_metric="a.rank",
            execution_timeout=10,
            grading_timeout=10,
            total_timeout=60,
            recovery=dict(max_retries=0),
        ),
    )
    directory = tmp_path / "run"

    def interrupt_at(run, boundary):
        def checkpoint(label):
            if label == boundary:
                raise GroupInterrupted(label)

        run._kernel.checkpoint = checkpoint
        with pytest.raises(GroupInterrupted, match=boundary):
            run.run()

    trace = tmp_path / "turns.jsonl"
    target_log = directory / "task-calls.jsonl"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        interrupt_at(run, "group:all-proposals-recorded")
        assert run._kernel.journal.get("attempt-0-group:composition") is None
    before = trace.read_bytes()
    frozen_baseline = target_log.read_bytes()
    assert len(before.splitlines()) == 3
    assert len(frozen_baseline.splitlines()) == 4

    with resume_run(directory) as run:
        interrupt_at(run, "promotion:committed")
        assert run._kernel.journal.get("attempt-0-group:composition") is None
    assert trace.read_bytes() == before
    before_merge = target_log.read_bytes()
    assert before_merge.startswith(frozen_baseline)
    assert len(before_merge.splitlines()) == 7

    with resume_run(directory) as run:
        result = run.run()
        assert len(result["group_rounds"]) == 2
        for group_round in result["group_rounds"]:
            assert {name: d["status"] for name, d in group_round["decisions"].items()} == {
                "a": "promoted",
                "b": "rejected_gate",
                "c": "rejected_gate",
            }
        for index, round in enumerate(result["group_rounds"]):
            composition = run._kernel.journal.get(f"attempt-{index}-group:composition")
            accepted = round["decisions"]["a"]["candidate"]
            assert composition["accepted"] == [accepted]
            assert composition["owners"] == {"agents/a.txt": "a"}
            assert composition["snapshot_id"] == round["snapshot_id"]
            generation = run._kernel.archive.get(f"attempt-{index}-group-commit:snapshot")["event"]["generation"]
            assert generation["edit_base"]["snapshot_id"] == round["parent"]
            assert generation["additional_sources"] == [
                dict(
                    attempt_id=round["decisions"]["a"]["attempt_id"],
                    snapshot=dict(run_id=result["run_id"], snapshot_id=accepted),
                )
            ]
    assert trace.read_bytes().startswith(before)
    assert target_log.read_bytes().startswith(before_merge)
    turns = [json.loads(line) for line in (tmp_path / "turns.jsonl").read_text().splitlines()]
    assert len(turns) == 6
    for name in "abc":
        own = sorted([row for row in turns if row["role"] == name], key=lambda row: row["round"])
        assert [row["sequence"] for row in own] == [1, 2]
        assert len({row["session"] for row in own}) == 1
        assert own[0]["before"] == dict(a="5", b="5", c="5")
        assert own[1]["before"] == dict(a="4", b="5", c="5")
    calls = [json.loads(line) for line in (directory / "task-calls.jsonl").read_text().splitlines()]
    witnesses = [row for row in calls if isinstance(row["plan"]["round"], str)]
    assert [row["plan"]["round"] for row in witnesses] == [
        "group-root",
        "attempt-0-group",
        "attempt-1-group",
    ]
    assert witnesses[-1]["snapshot"] == result["selected_version"]
    assert len(calls) == 27  # 24 scoring games plus three showcases.
    for index, round in enumerate(result["group_rounds"]):
        current = [row for row in calls if row["plan"]["round"] == index]
        assert len({row["plan"]["seed"] for row in current}) == 1
        assert all(row["plan"]["order"] in round["orders"] for row in current)
        frozen = dict(a=str(5 - index), b="5", c="5")
        assert all(sum(row["values"][name] != frozen[name] for name in "abc") <= 1 for row in current)
    store = SnapshotStore(directory, FileRules(lambda _: True, "group-test"), create=False)
    selected = store.load(result["selected_version"])
    assert {name: selected.files[f"agents/{name}.txt"].content for name in "abc"} == dict(a=b"3", b=b"5", c=b"5")
    with resume_run(directory) as run:
        assert run.run() == result
    assert len((tmp_path / "turns.jsonl").read_text().splitlines()) == 6
    assert len((directory / "task-calls.jsonl").read_text().splitlines()) == 27

    from corsi.kernel.checkpoint.branch import create

    output = tmp_path / "branch"
    create(directory, output, selection=dict(source_run_id=result["run_id"], checkpoint_id="round:1"))
    directory.rename(tmp_path / "moved-source")
    with resume_run(output) as run:
        branched = run.run()
        assert branched["selected_version"] == result["selected_version"]
        assert branched["group_rounds"][1]["orders"] == result["group_rounds"][1]["orders"]
    calls = [json.loads(line) for line in (output / "task-calls.jsonl").read_text().splitlines()]
    scoring = [row for row in calls if isinstance(row["plan"]["round"], int)]
    assert len(scoring) == 12
    assert all(row["plan"]["round"] == 1 for row in scoring)
    showcases = [row for row in calls if isinstance(row["plan"]["round"], str)]
    assert [row["plan"]["round"] for row in showcases] == ["group-root", "attempt-1-group"]
    assert showcases[-1]["snapshot"] == branched["selected_version"]


class Driver(OfflineSessionDriver):
    def normalize_config(self, config):
        value = fields(config, dict(env_names=["PYTHONPATH"]), ("trace",))
        return value

    def run_turn(self, turn, workspace, prompt_file, state_dir):
        config = self.normalize_config(turn["driver"])
        prompt = prompt_file.read_text()
        if "TASK CONTEXT" not in prompt:
            raise AssertionError
        index, role = re.search(r"attempt-(\d+)-agent-([abc])", turn["attempt_id"]).groups()
        path = Path(turn["directory"]) / "native.json"
        previous = read_json(path) if path.exists() else {"history": [], "session": "group-session-" + role}
        if not (turn["previous_session_id"] == (previous["session"] if previous["history"] else None)):
            raise AssertionError
        before = {name: (workspace / f"agents/{name}.txt").read_text() for name in "abc"}
        # A real rendezvous proves all three managed calls are in flight together.
        ready = Path(config["trace"]).parent / "ready" / index
        ready.mkdir(parents=True, exist_ok=True)
        (ready / role).touch()
        until = time.monotonic() + 20
        while len(list(ready.iterdir())) < 3 and time.monotonic() < until:
            time.sleep(0.02)
        if not (len(list(ready.iterdir())) == 3):
            raise AssertionError("Group workers were serialized")
        target = workspace / f"agents/{role}.txt"
        target.write_text(
            str(int(before[role]) - 1) if role == "a" else str(int(before[role]) + 1) if role == "b" else "invalid"
        )
        entry = dict(
            role=role,
            round=int(index),
            before=before,
            sequence=turn["sequence"],
            session=previous["session"],
        )
        previous["history"].append(entry)
        write_json(path, previous)
        with open(config["trace"], "a") as log:
            log.write(json.dumps(entry) + "\n")
        receipt = {
            key: turn[key]
            for key in TURN_IDENTITY
        }
        receipt.update(
            status="completed",
            dispatched=True,
            safe_to_resume=True,
            native_session_id=previous["session"],
            resumed=len(previous["history"]) > 1,
            history_evidence=dict(prior_turns=len(previous["history"]) - 1),
            lifecycle=dict(process_exited=True),
        )
        write_json(Path(turn["receipt_path"]), receipt)
        return dict(status="completed", native_session_id=previous["session"])


class Target:
    execution_timeout = 10
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    def __init__(self):
        self.directory = None

    @classmethod
    def from_runtime(cls, config, runtime):
        value = cls()
        value.directory = Path(runtime["directory"])
        return value

    def execute(self, snapshot_id, task, *, timeout):
        store = SnapshotStore(self.directory, FileRules(lambda _: True, "group-test"), create=False)
        with store.materialize(store.load(snapshot_id)) as workspace:
            values = {name: (workspace / f"agents/{name}.txt").read_text() for name in "abc"}
        with (self.directory / "task-calls.jsonl").open("a") as log:
            log.write(
                json.dumps(
                    dict(
                        snapshot=snapshot_id,
                        values=values,
                        plan=task.public_input["optimization_group"],
                    )
                )
                + "\n"
            )
        if "invalid" in values.values():
            return dict(status="failed", output=None, elapsed=0.001)
        return dict(status="completed", output=values, elapsed=0.001)


class Benchmark:
    grading_timeout = 10
    retry_safe = True
    grader_id, runtime_id = "group-offline-grader", "group-offline-runtime"
    metrics = {
        name + ".rank": dict(unit="rank", direction="minimize", aggregation="mean", zero_is_failure=False)
        for name in "abc"
    }
    failure_scores = {name + ".rank": 999.0 for name in "abc"}

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        return fields(config, {})

    @classmethod
    def prepare(cls, config, context):
        from tests.support.benchmark import prepare_benchmark

        return prepare_benchmark(
            cls,
            [
                dict(
                    task_id="arena-" + split,
                    content_id="arena-v1-" + split,
                    split=split,
                    public_input={},
                )
                for split in ("train", "val")
            ],
        )

    @classmethod
    def create(cls, prepared, context):
        return cls()

    def grade(self, task, output, *, timeout):
        assert task.public_input.get("evaluation_purpose") != "showcase"
        return dict(scores={name + ".rank": float(output["payload"][name]) for name in "abc"}, artifacts=[])
