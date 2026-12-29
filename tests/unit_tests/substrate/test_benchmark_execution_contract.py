# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify the execution contract at preparation, managed dispatch and grading."""

import json
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace

import pytest

from corsi.contracts.benchmark import Task, execution_spec, validate_execution_input
from corsi.kernel.assembly import RunConflict, _validate_prepared
from corsi.kernel.dispatch.worker import decode, encode
from corsi.kernel.evaluation.evaluator import Evaluator, _execution_result
from corsi.substrate.preparation import ScoringContext
from tests.support.benchmark import evaluation_prepared
from tests.support.evaluation import Benchmark, Target

GIT = {"kind": "git"}
PATCH = {"kind": "git_patch"}
TEXT = {"kind": "text"}
WORKSPACE = dict(base_commit="a" * 40, artifact=dict(key="b" * 64, sha256="c" * 64))


class GitTarget(Target):
    @classmethod
    def validate_execution_spec(cls, config, spec):
        assert config == {}
        assert spec == dict(workspace=GIT, result=PATCH)


def test_execution_spec_and_task_wire_preserve_text_defaults():
    legacy = Task("id", "content", "test", {"prompt": "Question"})
    record = dict(
        task_id="id", content_id="content", split="test", public_input={"prompt": "Question"}, repetition=0, seed=None
    )
    assert legacy.to_record() == record
    wire = encode(legacy)
    assert "execution_input" not in wire["fields"]
    assert decode(wire) == legacy
    assert execution_spec({"an_existing_condition": True}) == {"result": TEXT}
    assert execution_spec({"workspace": GIT}) == dict(workspace=GIT, result=TEXT)
    assert validate_execution_input(execution_spec({}), None) is None

    newer = replace(legacy, execution_input={"workspace": WORKSPACE})
    assert decode(encode(newer)) == newer
    assert newer.to_record()["execution_input"] == {"workspace": WORKSPACE}
    assert (
        validate_execution_input(execution_spec(dict(workspace=GIT, result=PATCH)), newer.execution_input) == WORKSPACE
    )


@pytest.mark.parametrize(
    "conditions",
    [
        {"workspace": None},
        {"workspace": {"kind": "git", "mount": "/tmp"}},
        {"result": PATCH},
        {"result": {"kind": []}},
        {"result": {"kind": "unknown"}},
    ],
)
def test_execution_spec_rejects_invalid_descriptors(conditions):
    with pytest.raises(ValueError):
        execution_spec(conditions)


def test_preparation_validates_task_receipt_and_selected_target(tmp_path):
    task = Task(
        "id",
        "content",
        "test",
        {"prompt": "Patch"},
        execution_input={
            "workspace": WORKSPACE,
        },
    )
    prepared = evaluation_prepared(Benchmark(), [task])
    prepared["conditions"]["execution"] = dict(workspace=GIT, result=PATCH)
    adapter = dict(module=__name__, name="GitTarget", config={})
    config = dict(
        target={"adapter": adapter}, orchestrator={"use": "evaluation"}, evaluation={"benchmark": {"metering": "none"}}
    )
    assert _validate_prepared(prepared, tmp_path, config) == (task,)
    with pytest.raises(RunConflict, match="does not support a Git workspace"):
        _validate_prepared(
            prepared,
            tmp_path,
            dict(
                config,
                target={
                    "adapter": dict(
                        adapter,
                        name="Target",
                    )
                },
            ),
        )

    prepared["tasks"][0]["execution_input"] = {
        "workspace": dict(
            WORKSPACE,
            artifact={
                "path": "preparation/private/answer",
                "sha256": "c" * 64,
            },
        )
    }
    with pytest.raises(RunConflict, match="Invalid Git workspace artifact receipt"):
        _validate_prepared(prepared, tmp_path, config)


@pytest.mark.parametrize("conditions", [{"result": TEXT}, {"workspace": GIT}])
def test_declared_text_requires_an_answer_and_does_not_collect_a_patch(conditions):
    task = Task("id", "content", "test", {"prompt": "Inspect"})
    receipt = dict(output={}, status="completed", elapsed=0.1, answer="found")
    target = Target()
    spec = execution_spec(conditions)
    result = _execution_result(receipt, task, "snapshot", target, spec=spec)
    assert result["answer"] == "found"
    assert "result_artifacts" not in result
    without_answer = dict(receipt)
    del without_answer["answer"]
    with pytest.raises(ValueError, match="requires a text result"):
        _execution_result(without_answer, task, "snapshot", target, spec=spec)
    assert _execution_result(without_answer, task, "snapshot", target)["payload"] == {}


def test_declared_patch_requires_named_git_patch():
    task = Task("id", "content", "test", {"prompt": "Inspect"})
    receipt = dict(output={}, status="completed", elapsed=0.1, answer="found")
    target = Target()
    with pytest.raises(ValueError, match="requires a named Git patch"):
        _execution_result(
            receipt,
            task,
            "snapshot",
            target,
            spec=execution_spec(
                {
                    "workspace": GIT,
                    "result": PATCH,
                }
            ),
        )


def test_named_patch_crosses_grading_boundary_and_reuses_durable_execution(tmp_path):
    task = Task(
        "id",
        "content",
        "test",
        {"prompt": "Patch"},
        execution_input={
            "workspace": WORKSPACE,
        },
    )
    prepared = evaluation_prepared(Benchmark(), [task])
    prepared["conditions"]["execution"] = dict(workspace=GIT, result=PATCH)
    context = ScoringContext(prepared, {}, directory=tmp_path, run_id="run", root_id="snapshot")

    patch = b"--- before\n+++ after\n"
    path = "agent-outputs/result.patch"
    destination = tmp_path / path
    destination.parent.mkdir()
    destination.write_bytes(patch)
    reference = dict(path=path, sha256=sha256(patch).hexdigest())

    class ResultTarget(Target):
        def execute(self, snapshot_id, task, *, timeout):
            self.calls.append(task.task_id)
            return dict(
                output={},
                elapsed=0.1,
                status="completed",
                artifacts=[reference],
                result_artifacts={"git_patch": reference},
            )

    class Interrupted(BaseException):
        pass

    class Grader(Benchmark):
        def grade(self, task, output, *, timeout):
            assert context.read_execution_artifact(output, "git_patch") == patch
            return dict(scores={"score": 1}, artifacts=[])

    class Recorder(list):
        archive = SimpleNamespace(directory=tmp_path)

        def __call__(self, fact):
            self.append(fact)
            if fact["kind"] == "call" and fact["call"]["stage"] == "execute":
                raise Interrupted

        def load(self, evaluation_id):
            return self

    target, grader, recorder = ResultTarget(), Grader(), Recorder()
    options = dict(
        run_id="run", evaluation_id="evaluation", snapshot_id="snapshot", split="test", include_execution_inputs=True
    )
    with pytest.raises(Interrupted):
        Evaluator((task,), target, grader, recorder, prepared=prepared).evaluate(**options)

    report = Evaluator((task,), target, grader, recorder, prepared=prepared).evaluate(**options)
    assert report["metrics"] == {"score": 1.0}
    assert target.calls == [task.task_id]
    expected = dict(
        public_input=task.public_input,
        execution_input=task.execution_input,
        execution=prepared["conditions"]["execution"],
    )
    assert report["conditions"]["execution_inputs"] == [
        [
            task.task_id,
            sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest(),
        ]
    ]

    result = dict(artifacts=[reference], result_artifacts={"git_patch": reference})
    with pytest.raises(ValueError, match="Invalid named execution artifact"):
        context.read_execution_artifact(dict(result, artifacts=[]), "git_patch")
    private = dict(reference, path="preparation/private/answer")
    with pytest.raises(ValueError, match="Invalid named execution artifact"):
        context.read_execution_artifact(
            dict(
                artifacts=[private],
                result_artifacts={
                    "git_patch": private,
                },
            ),
            "git_patch",
        )
    destination.write_bytes(b"changed")
    with pytest.raises(ValueError, match="Execution artifact digest changed"):
        context.read_execution_artifact(result, "git_patch")


def test_git_broker_uses_only_its_configured_store_and_verifies_receipts(tmp_path, monkeypatch):
    from corsi.substrate.sandbox.git_workspace import WORKSPACE_STORE, workspace_mounts

    primary = tmp_path / "current"
    primary.mkdir()
    patch_input = b"workspace archive"
    key = sha256(patch_input).hexdigest()
    artifact = dict(key=key, sha256=key)
    monkeypatch.delenv(WORKSPACE_STORE, raising=False)
    with pytest.raises(ValueError, match="no trusted Repository workspace source artifact directory"):
        workspace_mounts({"artifact": artifact})

    monkeypatch.setenv(WORKSPACE_STORE, str(primary))
    (primary / f"{key}.json").write_text(json.dumps(artifact))
    archive = primary / f"{key}.tar.gz"
    archive.write_bytes(patch_input)
    assert workspace_mounts({"artifact": artifact})[0]["Source"] == str(archive)

    (primary / f"{key}.json").write_text(json.dumps(dict(artifact, sha256="0" * 64)))
    with pytest.raises(ValueError, match="receipt is missing or differs"):
        workspace_mounts({"artifact": artifact})
