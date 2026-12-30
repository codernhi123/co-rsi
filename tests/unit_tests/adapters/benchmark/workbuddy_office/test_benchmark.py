# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline Office preparation, isolation and evidence contracts."""

import io
import json
import tarfile
import time
from dataclasses import replace

import pytest

from corsi.adapters.benchmark.judge.client import empty_usage
from corsi.adapters.benchmark.pinned_data import digest
from corsi.adapters.benchmark.workbuddy_office import dataset, verifier, worker, workspace
from corsi.adapters.benchmark.workbuddy_office.benchmark import CompositeOffice, RuleOffice
from corsi.adapters.target.sandbox_agent import SandboxAgentTarget
from corsi.contracts.benchmark import AdapterError, Task
from corsi.contracts.evaluation import ExecutionUncertain
from corsi.contracts.evaluation_artifacts import ArtifactManifest
from corsi.kernel.evaluation.evaluator import _execution_result
from corsi.substrate.preparation import ScoringContext
from corsi.substrate.sandbox.backends.protocol import BackendCapabilities, ExecResult
from corsi.substrate.sandbox.payload import pack_relative_tar


class Context:
    run_id = "run"
    manifest = ArtifactManifest(
        run_id="run", task_id="case", execution_id="exec", snapshot_id="id", handoff_mode="snapshot", snapshot_ref="ref"
    )

    def __init__(self):
        self.files = {}

    def write_bytes(self, path, content):
        self.files[path] = content
        return dict(path=path, sha256=digest(content))

    write_artifact = write_bytes

    def read_artifact(self, ref):
        return self.files[ref["path"]]

    def read_execution_artifact(self, result, name):
        assert name == "sandbox_manifest"
        return self.manifest.to_json().encode()

    def resolve_image(self, task, declared_image, *, task_id):
        assert not (task / "tests").exists()
        recipe = (task / "environment/Dockerfile").read_text()
        assert recipe.startswith("FROM clean\n") and "pip install" not in recipe
        assert "mkdir -p /workspace/output" in recipe and "git init" in recipe
        return "frozen"


class Backend:
    def __init__(self):
        self.removed = []
        self.archive = pack_relative_tar({"workspace/.git/HEAD": b"main", "workspace/file": b"changed"})

    async def preflight(self, level):
        assert level == "runc"

    async def snapshot(self, handle):
        raise AssertionError

    async def create_offline_from_snapshot(self, ref, spec):
        assert ref == "ref" and spec.network_mode == "no-network"
        return "candidate"

    async def create(self, spec):
        assert spec.image == "clean" and not spec.mounts and spec.network_mode == "no-network"
        return "clean"

    async def copy_out(self, handle, paths, *, allow_nested_git=False):
        assert allow_nested_git
        assert handle == "candidate" and paths == ["/workspace"]
        return self.archive, {}

    async def exec(self, handle, argv, *, command_id, timeout_sec):
        assert handle == "clean"
        return ExecResult(command_id, 0, "", "", 1, None, False)

    async def copy_in(self, handle, payload, dest):
        assert handle == "clean" and dest == "/"
        with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
            assert tar.extractfile("workspace/file").read() == b"changed"
            assert set(tar.getnames()) == {"workspace/.git/HEAD", "workspace/file"}

    async def destroy(self, handle):
        self.removed.append(handle)
        return True

    async def delete_snapshot(self, ref):
        self.removed.append(ref)
        return True


@pytest.fixture
def office(tmp_path, monkeypatch, request):
    task = tmp_path / "tasks/case"
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (tmp_path / "shared/verifier").mkdir(parents=True)
    (tmp_path / "shared/verifier/plugin.py").write_bytes(b"plugin")
    (tmp_path / "dataset.toml").write_bytes(b"dataset")
    (task / "instruction.md").write_bytes(b"prompt")
    (task / "task.toml").write_bytes(b"task")
    (task / "tests/gold").write_bytes(b"private")
    (task / "environment/Dockerfile").write_bytes(
        b"RUN tar xzf /tmp/workspace.tar.gz -C /workspace\nRUN pip install other\n"
        b"RUN mkdir -p /workspace/output\nRUN git init\n"
    )
    monkeypatch.setattr(dataset, "verified_tasks", lambda path: [("train", "case", task)])
    context, backend = Context(), Backend()
    monkeypatch.setattr(workspace, "acquire", lambda settings: backend)
    config = dict(manifest="manifest.json", image="clean")
    cls = RuleOffice
    if getattr(request, "param", None) == "composite":
        cls = CompositeOffice
        config["judge_model"] = dict(model="judge", max_calls=2, max_tokens=10)
        monkeypatch.setattr(worker, "runtime", lambda config: dict(config=config))
    prepared = cls.prepare(config, context, image_resolver=context)
    assert not prepared["public_artifacts"]
    record = Task(**prepared["tasks"][0])
    assert record.public_input == {"prompt": "prompt"} and record.execution_input["workspace"]["image"] == "frozen"
    adapter = cls.create(prepared, context)
    return adapter, record, backend, dict(status="completed", snapshot_id="id")


@pytest.mark.parametrize(
    "path,invalid",
    [
        (("private_artifacts",), []),
        (("conditions", "metrics"), {}),
        (("conditions", "primary_metric"), "hacked"),
        (("conditions", "grading", "settings", "image"), "latest"),
    ],
)
def test_office_create_rejects_tampered_preparation(office, path, invalid):
    context = office[0].context
    config = dict(manifest="manifest.json", image="clean")
    prepared = RuleOffice.prepare(config, context, image_resolver=context)
    target = prepared
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = invalid
    with pytest.raises(ValueError, match="changed"):
        RuleOffice.create(prepared, context)


def test_isolated_grade(office, monkeypatch):
    adapter, task, backend, result = office

    async def verify(sandbox, handle, directory, **options):
        assert handle == "clean" and options["scoring"] == "rules"
        assert (directory / "tests/gold").read_bytes() == b"private"
        assert (directory.parents[1] / "shared/verifier/plugin.py").exists()
        return dict(score=0.4, rules_score=0.4, judge_score=None, evidence={"diagnostic": "private"})

    monkeypatch.setattr(verifier, "verify", verify)
    graded = adapter.grade(task, result, timeout=30)
    assert adapter.primary_metric == "rules_score"
    assert graded["scores"] == {"score": 0.4, "rules_score": 0.4}
    assert graded["public_feedback"] == dict(scoring="rules", scores=graded["scores"])
    assert "token_usage" not in graded
    assert json.loads(adapter.context.read_artifact(graded["artifacts"][0]))["evidence"]["diagnostic"] == "private"
    assert backend.removed == ["candidate", "clean", "ref"]


@pytest.mark.parametrize("change", [dict(handoff_mode="bundle"), dict(task_id="other"), dict(snapshot_id="other")])
def test_refuse_lossy_or_wrong_handoff(office, change):
    adapter, task, backend, result = office
    adapter.context.manifest = replace(adapter.context.manifest, **change)
    with pytest.raises(AdapterError):
        adapter.grade(task, result, timeout=30)
    assert backend.removed == []


def test_reject_non_workspace(office):
    adapter, task, backend, result = office
    backend.archive = pack_relative_tar({"tests/gold": b"forged"})
    assert adapter.grade(task, result, timeout=30)["scores"]["score"] == 0
    assert backend.removed == ["candidate", "ref"]


@pytest.mark.parametrize("office", ["composite"], indirect=True)
def test_partial_usage_on_error(office, monkeypatch):
    adapter, task, backend, result = office
    assert adapter.usage_provider == "openai_compatible" and adapter.usage_model == "judge"

    async def verify(*args, **kwargs):
        usage = dict(empty_usage(), input_tokens=5, output_tokens=2, requests=2, n_unknown=1)
        raise verifier.VerificationError("private", dict(usage=usage))

    monkeypatch.setattr(verifier, "verify", verify)
    with pytest.raises(AdapterError) as failed:
        adapter.grade(task, result, timeout=30)
    receipt = failed.value.facts["token_usage"]
    assert not receipt["complete"] and receipt["usage"] == dict(
        input_tokens=5, output_tokens=2, cache_read_tokens=0, cache_write_tokens=0
    )
    assert backend.removed == ["candidate", "clean", "ref"]


def test_uncertain_preserves_resources(office, monkeypatch):
    adapter, task, backend, result = office

    async def verify(*args, **kwargs):
        raise ExecutionUncertain("pending")

    monkeypatch.setattr(verifier, "verify", verify)
    with pytest.raises(ExecutionUncertain):
        adapter.grade(task, result, timeout=30)
    assert backend.removed == ["candidate"]


def test_corrupt_private_package_releases_snapshot(office):
    adapter, task, backend, result = office
    adapter.context.files[adapter.packages[task.task_id]["path"]] = b"changed"
    with pytest.raises(AdapterError):
        adapter.grade(task, result, timeout=30)
    assert backend.removed == ["ref"]


@pytest.mark.parametrize("office", ["composite"], indirect=True)
def test_composite_report_and_no_holdout_feedback(office, monkeypatch):
    adapter, task, _, result = office

    async def verify(*args, **kwargs):
        return dict(
            score=0.5,
            rules_score=0.4,
            judge_score=0.6,
            evidence=dict(usage=dict(empty_usage(), requests=1, input_tokens=8, output_tokens=3, cache_tokens=2)),
        )

    monkeypatch.setattr(verifier, "verify", verify)
    graded = adapter.grade(replace(task, split="val"), result, timeout=30)
    assert adapter.primary_metric == "composite_score"
    assert graded["scores"] == dict(score=0.5, composite_score=0.5, rules_score=0.4, judge_score=0.6)
    assert set(adapter.metrics) == set(graded["scores"]) | {"tokens"}
    assert "public_feedback" not in graded
    assert graded["token_usage"]["usage"] == dict(
        input_tokens=8, output_tokens=3, cache_read_tokens=2, cache_write_tokens=0
    )


class Candidate(Backend):
    def capabilities(self):
        return BackendCapabilities("docker_runc", "runc", True, True, True)

    async def create(self, spec):
        assert spec.image == "frozen" and spec.working_dir == "/workspace"
        return "stage-a"

    async def copy_in(self, handle, payload, dest):
        assert dest == "/workspace" and handle == "stage-a"
        with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
            assert archive.getnames() == ["instruction.md"]

    async def exec(self, handle, argv, **kwargs):
        return ExecResult("candidate", 0, "private", "", 1, None, False)

    async def snapshot(self, handle):
        return "ref"


def test_target_published_manifest_through_evaluator(office, tmp_path, monkeypatch):
    adapter, task, backend, _ = office
    target = SandboxAgentTarget(tmp_path, "run", dict(agent_argv=["true"], handoff_mode="snapshot"))
    monkeypatch.setattr(target, "_load_candidate_files", lambda snapshot: {})
    monkeypatch.setattr(target, "_acquire_runtime", lambda *args: (Candidate(), None, None, None))
    raw = target.execute("id", task, timeout=30)
    result = _execution_result(
        raw, task, "id", target, spec=dict(workspace=dict(kind="sandbox_image"), result=dict(kind="sandbox_artifacts"))
    )
    context = ScoringContext(
        dict(public_artifacts=[], private_artifacts=[]), {}, directory=tmp_path, run_id="run", root_id="id"
    )
    monkeypatch.setattr(adapter.context, "read_execution_artifact", context.read_execution_artifact)

    async def verify(*args, **kwargs):
        return dict(score=1, rules_score=1, judge_score=None, evidence={})

    monkeypatch.setattr(verifier, "verify", verify)
    graded = adapter.grade(task, result, timeout=30)
    assert graded["scores"]["rules_score"] == 1
    assert "private" not in json.dumps(graded["public_feedback"])
    assert backend.removed == ["candidate", "clean", "ref"]


def test_outer_deadline_preserves_cleanup(office, monkeypatch):
    adapter, task, backend, result = office
    monkeypatch.setenv("CORSI_EXECUTION_DEADLINE", str(time.time() - 1))
    with pytest.raises(AdapterError) as exc:
        adapter.grade(task, result, timeout=30)
    assert isinstance(exc.value.__cause__, TimeoutError)
    assert backend.removed == ["ref"]


def test_static_contracts():
    assert RuleOffice.metering == "none" and RuleOffice.no_model
    assert CompositeOffice.metering == "external" and not CompositeOffice.no_model


@pytest.mark.parametrize(
    "cls,changes",
    [
        (RuleOffice, dict(judge_model=None)),
        (RuleOffice, dict(scoring="rules")),
        (CompositeOffice, {}),
        (CompositeOffice, dict(judge_model=dict(model="m", base_url="bad"))),
    ],
)
def test_invalid_grading_config(tmp_path, cls, changes):
    with pytest.raises(ValueError):
        cls.resolve_config(dict(manifest="index", image="base", **changes), base_dir=tmp_path)
