# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline native-protocol coverage; no model endpoint is contacted."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from corsi.adapters.worker.continuous_session.manager import SCHEMA, SessionManager, read_json
from corsi.adapters.worker.jiuwenswarm import session as native


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    source, core = tmp_path / "swarm", tmp_path / "core"
    resource = source / "jiuwenswarm/resources/config.yaml"
    resource.parent.mkdir(parents=True)
    core.mkdir()
    resource.write_text(
        yaml.safe_dump(
            dict(
                rsi={},
                symphony={"evolution": {"flow": {}}},
                react={"evolution": {}, "ttse": {}},
                memory={},
                task_memory={},
                modes={"agent": {"memory": {}}},
                auto_recap={},
            )
        )
    )
    cfg = dict(
        source_dir=str(source),
        core_source_dir=str(core),
        api_key_env="TEST_MODEL_KEY",
        base_url_env="TEST_MODEL_BASE",
        timeout=10,
        preflight_timeout=2,
    )
    monkeypatch.setenv("TEST_MODEL_KEY", "not-a-real-key")
    monkeypatch.setenv("TEST_MODEL_BASE", "http://unused.invalid/v1")
    record = SimpleNamespace(calls=[], verifications=[], session=None, fault=None, parent_files=[], deliver=None)

    async def verify(path, pin, resources, **kwargs):
        record.verifications.append((path, pin))

    class Process:
        def __init__(self):
            self.stdout, self.stderr = b"", b""
            self.process = SimpleNamespace(returncode=0)
            self.state = dict(
                process_exited=True,
                scope_assigned=True,
                scope_closed=True,
                cleanup_error=None,
                returncode=0,
            )

        async def execute(self, command, payload, **kwargs):
            entry = Path(command[2])
            assert entry.is_file()
            assert entry.parent.name == "runtime" and entry.name == "run_agent.py"
            assert entry in native.JiuwenSwarmSessionDriver().implementation_files()
            request = json.loads(payload)
            record.calls.append((copy.deepcopy(request), kwargs))
            self.stderr = b"not-a-real-key http://unused.invalid/v1"
            if record.fault == "timeout":
                raise TimeoutError("native run timed out")
            if request["type"] == "run":
                sid = request.get("session_id", "persisted-native-session")
                product = Path(request["workspace"]["project_dir"])
                record.parent_files.append(
                    {p.relative_to(product).as_posix(): p.read_text() for p in product.rglob("*") if p.is_file()}
                )
                assert str(product) in request["input"]
                record.session = dict(
                    session_id=sid,
                    channel_id="process_cli",
                    mode="agent.work.normal",
                    # Pinned Jiuwen binds project_dir once and stores the resolved
                    # model selection key, rather than the request alias/name.
                    project_dir=(record.session or {}).get("project_dir", str(product)),
                    model="offline-model#0",
                    message_count=(record.session or {}).get("message_count", 0) + 2,
                )
                (product / "main.py").write_text("candidate delivery\n")
                (product / "stale.txt").write_text("only from the previous candidate\n")
                if record.fault == "delivery-link":
                    (product / "external.txt").symlink_to(runtime_secret)
                if record.deliver is not None:
                    record.deliver(product)
                result = dict(
                    schema_version="0.1",
                    type="result",
                    sequence=0,
                    request_id=request["request_id"],
                    session_id=sid,
                    status="completed",
                    exit_code=0,
                    error=None,
                    usage=dict(input_tokens=100, output_tokens=20, total_tokens=120, model_calls=1),
                )
                if record.fault == "different-run-session":
                    result["session_id"] = "different-session"
            else:
                result = dict(
                    schema_version="0.1",
                    type="query_result",
                    sequence=0,
                    request_id=request["request_id"],
                    operation="session.get",
                    status="completed",
                    exit_code=0,
                    error=None,
                    data={"session": copy.deepcopy(record.session)},
                )
                if record.fault == "query-identity":
                    result["request_id"] = "wrong-request"
                if record.fault in (
                    "empty-history",
                    "model",
                    "model-name-only",
                    "model-other-index",
                    "workspace",
                    "channel",
                    "mode",
                    "session",
                ):
                    key, value = {
                        "empty-history": ("message_count", 0),
                        "model": ("model", "other-model"),
                        "model-name-only": ("model", "offline-model"),
                        "model-other-index": ("model", "offline-model#1"),
                        "workspace": ("project_dir", "/old-parent"),
                        "channel": ("channel_id", "other-channel"),
                        "mode": ("mode", "agent.code.normal"),
                        "session": ("session_id", "other-session"),
                    }[record.fault]
                    result["data"]["session"][key] = value
                if record.fault == "no-growth":
                    result["data"]["session"]["message_count"] = 2
            if record.fault == "cleanup":
                self.state["scope_closed"] = False
            self.stdout = (json.dumps(result) + "\n").encode()
            return self.stdout, self.stderr

    monkeypatch.setattr(native.upstream, "verify_source", verify)
    monkeypatch.setattr(native, "ProcessRun", Process)
    runtime_secret = tmp_path / "external-secret.txt"
    runtime_secret.write_text("outside the product\n")
    record.cfg, record.root = cfg, tmp_path
    return record


def turn_for(runtime, sequence=1, previous=None):
    work = runtime.root / f"parent-{sequence}"
    state = runtime.root / f"state-{sequence}"
    work.mkdir(exist_ok=True)
    state.mkdir(exist_ok=True)
    (work / "main.py").write_text(f"current parent {sequence}\n")
    prompt = state / "TASK.md"
    prompt.write_text(f"Use current parent {sequence} in {work}")
    turn = dict(
        schema=SCHEMA,
        scope_id="test-native-run-0001",
        binding="a" * 64,
        backend="jiuwenswarm",
        attempt_id=f"attempt-{sequence - 1}",
        call_key=f"attempt-{sequence - 1}:optimize",
        sequence=sequence,
        directory=str(runtime.root / "conversation"),
        receipt_path=str(state / "receipt.json"),
        parent_snapshot=str(sequence) * 64,
        previous_session_id=previous,
        model="offline-model",
        driver=runtime.cfg,
        history_policy="best_effort",
        max_product_bytes=1024 * 1024,
    )
    return turn, work, prompt, state


def run(runtime, sequence=1, previous=None):
    args = turn_for(runtime, sequence, previous)
    result = native.JiuwenSwarmSessionDriver().run_turn(*args)
    return result, read_json(Path(args[0]["receipt_path"]))


def managed_run(runtime, sequence=1):
    args = turn_for(runtime, sequence)
    manager = SessionManager(
        args[0]["directory"],
        scope_id=args[0]["scope_id"],
        binding=args[0]["binding"],
        backend=args[0]["backend"],
    )
    with manager.turn(attempt_id=args[0]["attempt_id"], parent_snapshot=args[0]["parent_snapshot"]) as lease:
        args[0].update(lease.turn)
        result = native.JiuwenSwarmSessionDriver().run_turn(*args)
        lease.validate_delivery()
    return result, read_json(Path(args[0]["receipt_path"]))


def test_two_turns_resume_one_id_and_bind_new_parent(runtime, monkeypatch):
    monkeypatch.setenv("CORSI_JIUWEN_COMPACT_OBSERVATIONS", "1")
    first, receipt = run(runtime)
    second, resumed = run(runtime, 2, first["native_session_id"])
    assert first["native_session_id"] == second["native_session_id"]
    assert receipt["resumed"] is False and resumed["resumed"] is True
    assert receipt["usage"]["total_tokens"] == resumed["usage"]["total_tokens"] == 120
    assert receipt["usage"]["sequence"] == 1 and resumed["usage"]["sequence"] == 2
    assert [r["type"] for r, _ in runtime.calls] == ["run", "query", "query", "run", "query"]
    assert all("CORSI_JIUWEN_COMPACT_OBSERVATIONS" not in call["env"] for _, call in runtime.calls)
    a, b = [r for r, _ in runtime.calls if r["type"] == "run"]
    assert "session_id" not in a and b["session_id"] == first["native_session_id"]
    assert a["agent"] == b["agent"]
    assert a["workspace"] == b["workspace"]
    assert b["workspace"]["project_dir"] == str(runtime.root / "conversation/native/workspace")
    assert runtime.parent_files == [
        {"main.py": "current parent 1\n"},
        {"main.py": "current parent 2\n"},
    ]
    assert (runtime.root / "parent-2/main.py").read_text() == "candidate delivery\n"
    assert (runtime.root / "parent-2/stale.txt").is_file()
    assert a["skills"] == b["skills"] == a["mcp"] == b["mcp"] == []
    assert resumed["history_evidence"] == dict(
        prior_message_count=2,
        message_count=4,
        native_history_persisted=True,
        full_history_verified=False,
    )
    assert all(item["scope_closed"] for item in resumed["lifecycle"])
    for path in (runtime.root / "state-2").glob("jiuwen-*-stderr.txt"):
        assert "not-a-real-key" not in path.read_text() and "unused.invalid" not in path.read_text()
    config = yaml.safe_load((runtime.root / "conversation/native/data/config/config.yaml").read_text())
    assert config["models"]["defaults"][0]["alias"] == native.MODEL_ID


@pytest.mark.parametrize(
    "fault",
    [
        "workspace",
        "delivery-link",
    ],
)
def test_invalid_native_outcome_has_no_safe_delivery(runtime, fault):
    runtime.fault = fault
    args = turn_for(runtime)
    with pytest.raises((ValueError, RuntimeError, TimeoutError)):
        native.JiuwenSwarmSessionDriver().run_turn(*args)
    receipt = read_json(Path(args[0]["receipt_path"]))
    assert receipt["status"] == "failed" and receipt["safe_to_resume"] is False
    assert args[1].joinpath("main.py").read_text() == "current parent 1\n"
    assert (runtime.root / "conversation/native/data/config/config.yaml").is_file()


@pytest.mark.parametrize("fault", ["different-run-session"])
def test_resume_rejects_changed_session_or_no_history_growth(runtime, fault):
    first, _ = run(runtime)
    runtime.fault = fault
    args = turn_for(runtime, 2, first["native_session_id"])
    with pytest.raises(ValueError):
        native.JiuwenSwarmSessionDriver().run_turn(*args)
    assert read_json(Path(args[0]["receipt_path"]))["safe_to_resume"] is False


def test_external_history_change_is_rejected_before_next_run(runtime):
    first, _ = run(runtime)
    runtime.session["message_count"] += 1
    with pytest.raises(ValueError, match="outside this operator"):
        run(runtime, 2, first["native_session_id"])
    assert sum(r["type"] == "run" for r, _ in runtime.calls) == 1


def test_full_required_rejected_before_process_or_verifier(runtime):
    args = turn_for(runtime)
    args[0]["history_policy"] = "full_required"
    with pytest.raises(ValueError, match="full uncompressed"):
        native.JiuwenSwarmSessionDriver().run_turn(*args)
    assert not runtime.calls and not runtime.verifications


def test_explicit_training_tools_and_native_limits_reach_request(runtime):
    runtime.cfg.update(
        tools=[*native.TOOLS, "bash"],
        trusted_dirs=[str(runtime.root / "history")],
        max_turns=None,
        max_tokens=None,
        shell_type="bash",
    )
    run(runtime)
    request = next(row for row, _ in runtime.calls if row["type"] == "run")
    assert request["agent"]["tools"] == [*native.TOOLS, "bash"]
    assert request["permissions"]["tools"]["bash"] == "allow"
    assert str(runtime.root / "history") in request["workspace"]["trusted_dirs"]
    assert request["max_turns"] is None and request["agent"]["max_iterations"] is None
    config = yaml.safe_load((runtime.root / "conversation/native/data/config/config.yaml").read_text())
    assert config["models"]["defaults"][0]["model_config_obj"].get("max_tokens") is None
    assert config["react"]["max_iterations"] is None
    assert config["progressive_tool_enabled"] is False
    assert 'shell_type="bash"' in request["agent"]["instructions"]
    runtime.cfg["max_turns"] = 1001
    with pytest.raises(ValueError, match="1000"):
        native.JiuwenSwarmSessionDriver().normalize_config(runtime.cfg)
    runtime.cfg["max_turns"] = 1000
    assert native.JiuwenSwarmSessionDriver().normalize_config(runtime.cfg)["max_turns"] == 1000


def test_checkpointless_native_data_is_not_silently_reused(runtime):
    data = runtime.root / "conversation/native/data"
    data.mkdir(parents=True)
    unknown = data / "unknown-session.json"
    unknown.write_text("{}")
    with pytest.raises(ValueError, match="unclaimed native"):
        managed_run(runtime)
    assert not runtime.calls
    assert unknown.read_text() == "{}"
    assert read_json(runtime.root / "conversation/session.json")["status"] == "blocked"


def test_copyback_preserves_full_tree_including_readonly_changes_and_deletions(runtime):
    args = turn_for(runtime)
    work = args[1]
    (work / "reference.txt").write_text("observable original\n")
    (work / "nested").mkdir()
    (work / "nested/deleted.txt").write_text("remove this file\n")

    def deliver(product):
        (product / "reference.txt").write_text("observable changed\n")
        (product / "nested/deleted.txt").unlink()
        (product / "nested/added.txt").write_text("new nested delivery\n")

    runtime.deliver = deliver
    native.JiuwenSwarmSessionDriver().run_turn(*args)
    assert {p.relative_to(work).as_posix(): p.read_text() for p in work.rglob("*") if p.is_file()} == {
        "main.py": "candidate delivery\n",
        "stale.txt": "only from the previous candidate\n",
        "reference.txt": "observable changed\n",
        "nested/added.txt": "new nested delivery\n",
    }
    # The driver cannot silently hide a readonly change; the existing outer
    # Scope checker must receive it and decide whether to reject the candidate.
    assert read_json(Path(args[0]["receipt_path"]))["status"] == "completed"


def test_oversized_native_delivery_never_copies_back(runtime):
    from corsi.contracts.validation import InvalidOperatorOutput

    args = turn_for(runtime)
    args[0]["max_product_bytes"] = 128

    def deliver(product):
        return (product / "too-large.txt").write_bytes(b"x" * 129)

    runtime.deliver = deliver
    with pytest.raises(InvalidOperatorOutput, match="exceeds max_product_bytes"):
        native.JiuwenSwarmSessionDriver().run_turn(*args)
    assert {p.name: p.read_text() for p in args[1].iterdir()} == {"main.py": "current parent 1\n"}
    receipt = read_json(Path(args[0]["receipt_path"]))
    assert receipt["status"] == "failed" and receipt["safe_to_resume"] is False


def test_symlink_parent_root_is_rejected_before_native_dispatch(runtime):
    args = turn_for(runtime)
    real_parent = runtime.root / "real-parent"
    args[1].rename(real_parent)
    args[1].symlink_to(real_parent, target_is_directory=True)
    with pytest.raises(ValueError, match="regular directory"):
        native.JiuwenSwarmSessionDriver().run_turn(*args)
    assert not runtime.calls
    assert (real_parent / "main.py").read_text() == "current parent 1\n"


def test_symlink_native_product_root_is_rejected_before_resumed_run(runtime):
    first, _ = run(runtime)
    product = runtime.root / "conversation/native/workspace"
    old_product = runtime.root / "old-product"
    product.rename(old_product)
    product.symlink_to(old_product, target_is_directory=True)
    args = turn_for(runtime, 2, first["native_session_id"])
    with pytest.raises(ValueError, match="must not be a symlink"):
        native.JiuwenSwarmSessionDriver().run_turn(*args)
    assert sum(request["type"] == "run" for request, _ in runtime.calls) == 1
    assert args[1].joinpath("main.py").read_text() == "current parent 2\n"
    assert (old_product / "main.py").read_text() == "candidate delivery\n"
    assert read_json(Path(args[0]["receipt_path"]))["safe_to_resume"] is False
