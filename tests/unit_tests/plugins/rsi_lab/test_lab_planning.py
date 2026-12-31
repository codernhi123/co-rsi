# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline checks for standalone behavior on the shared experiment assistant."""

import asyncio
import json
import shutil
from time import monotonic
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from corsi.contracts.acp import SpawnSpec
from corsi.harness.runtime import RuntimeHandle
from corsi.lab import acp_planner
from corsi.lab import server as lab
from corsi.lab.acp_planner import AcpPlannerDriver
from corsi.lab.harnesses import Registry

pytestmark = pytest.mark.unit


def test_reopened_review_exposes_operator_choices_without_private_fields(tmp_path):
    api = lab.load_api()
    core = api.load_core()
    assistant = api.load_experiment_assistant()
    job_id = "a" * 32
    directory = core.lab_state_dir(tmp_path) / "experiment-assistant" / job_id
    directory.mkdir(parents=True)
    choices = {"optimize": "gepa_instruction"}
    state = {
        "id": job_id,
        "status": "review",
        "planner_runtime": "liteagent",
        "form": {"operators": choices, "role_profiles": {"target": "private"}},
    }
    core.write_managed_json(directory / "status.json", state)
    assert assistant.status(core, tmp_path, job_id)["form"] == {"operators": choices}


@pytest.mark.parametrize("content", [None, "{}", "searchqa: {num_epochs: true}", "searchqa: ["])
def test_invalid_shortcut_budget_blocks_only_quick_planning(tmp_path, monkeypatch, content):
    from tests.support.paths import PROJECT

    api = lab.load_api()
    core = api.load_core()
    assistant = api.load_experiment_assistant()
    base = "examples/searchqa/recipe.yaml"
    target = tmp_path / base
    target.parent.mkdir(parents=True)
    shutil.copyfile(PROJECT / base, target)
    aime = "examples/aime/recipe.yaml"
    (tmp_path / aime).parent.mkdir(parents=True)
    shutil.copyfile(PROJECT / aime, tmp_path / aime)
    config = tmp_path / "shortcuts.yaml"
    if content is not None:
        config.write_text(content, encoding="utf-8")
    monkeypatch.setattr(core, "SHORTCUTS_PATH", config)
    rows = {row["path"]: row for row in core.list_experiments(tmp_path)}
    assert rows[base]["quick_error"]
    assert rows[aime]["rounds_per_epoch"] > 0
    assert "quick_error" not in rows[aime] and "quick_num_epochs" not in rows[aime]
    with pytest.raises(ValueError, match="shortcuts.yaml"):
        assistant.plan_experiment(
            core, pytest.fail, tmp_path, "使用 SearchQA", 0, planner_runtime="liteagent", template_path=base
        )
    draft = core.create_experiment(tmp_path, dict(base=base, name="manual", action="preview-yaml"))
    assert yaml.safe_load(draft["content"])["orchestrator"]["config"]["num_epochs"] is None


def test_searchqa_shortcut_applies_one_epoch_to_reviewed_yaml_only(tmp_path, monkeypatch):
    from corsi.algorithm.gepa.config import budget
    from tests.support.paths import PROJECT

    base = "examples/searchqa/recipe.yaml"
    target = tmp_path / base
    target.parent.mkdir(parents=True)
    shutil.copyfile(PROJECT / base, target)
    api = lab.load_api()
    core = api.load_core()
    for name in ("corsi-experiment", "corsi-adapter"):
        shutil.copytree(PROJECT / ".agents/skills" / name, tmp_path / ".agents/skills" / name)

    def never_launch(*args, **kwargs):
        pytest.fail("a shortcut should not call ACP")

    assistant = api.load_experiment_assistant()
    review = assistant.plan_experiment(
        core, never_launch, tmp_path, "使用 SearchQA", 0, planner_runtime="liteagent", template_path=base
    )
    assert review["status"] == "review" and review["can_revise"]
    assert "训练 1 个周期，最多优化 2 轮" in review["message"]
    sections = review["action_proposal"]["plan_summary"]["sections"]
    assert len(sections) == 8
    assert sections["evaluation"]["benchmark"] == "searchqa"
    assert sections["environment"]["execution"] == "process"
    assert "runtime" not in sections["target"]
    assert review["history"][-1]["text"] == review["message"]
    recipe = yaml.safe_load(review["preview"])
    config = recipe["orchestrator"]["config"]
    counts = recipe["evaluation"]["benchmark"]["config"]["counts"]
    assert config["num_epochs"] == 1
    assert budget(config, counts["train"], counts["val"])[2] == review["summary"]["round_limit"] == 2
    assert review["summary"]["max_attempts"] == recipe["loop"]["max_attempts"] == 100
    regular = core.create_experiment(tmp_path, dict(base=base, name="manual", action="preview-yaml"))
    assert yaml.safe_load(regular["content"])["orchestrator"]["config"]["num_epochs"] is None

    # Exercise a general question and an unrelated edit through the shared job.
    def follow_up(prompt, plan, revision):
        def respond(directory, port, **options):
            assert options["revision"] == revision
            catalog = json.loads((directory / "workspace/catalog.json").read_text())
            assert all("quick_num_epochs" not in row for row in catalog["templates"])
            if "answer" not in plan:
                options["on_update"]({"stream": {"seq": 1, "reply": "已调整预算"}})
            core.write_managed_json(directory / "workspace" / f"plan-v{revision}.json", plan)
            return 0

        result = assistant.plan_experiment(core, respond, tmp_path, prompt, 0, review["id"], revision - 1)
        # Review runs framework subprocesses. Wait for this job even if another stream wakes us.
        deadline, seq = monotonic() + 30, 0
        while result["status"] == "planning":
            remaining = deadline - monotonic()
            assert remaining > 0, f"revision {revision} did not finish"
            result, seq = assistant.wait_stream(core, tmp_path, review["id"], seq, timeout=remaining)
        return result

    reply = follow_up("这个方案怎么评估？", {"answer": "按验证集正确率评估。"}, 2)
    assert reply["preview"] == review["preview"] and reply["reply"] == "按验证集正确率评估。"
    review = follow_up("加 Token 上限", {"base": base, "max_attempts": 100, "token_limit": 50000}, 3)
    assert review["summary"]["round_limit"] == 2
    assert review["summary"]["token_limit"] == 50000
    assert len(review["history"]) == 6
    assert review["reply"] == "已调整预算"
    review = assistant.change_role(
        core, tmp_path, review["id"], dict(role="worker", backend="liteagent", revision=review["revision"])
    )
    assert "reply" not in review and "stream" not in review
    assert review["history"][-1]["text"] == review["message"]
    assert review["summary"]["round_limit"] == 2
    # Each follow-up uses the previous review revision.
    for plan in ({"question": "需要多少轮？"}, {"base": "missing.yaml", "max_attempts": 1}):  # test-lint: allow-loop
        previous = review
        review = follow_up("尝试调整", plan, previous["revision"] + 1)
        assert review["status"] == "review"
        assert review["preview"] == previous["preview"]
        assert review["summary"] == previous["summary"]
        assert review["roles"] == previous["roles"]
    assert "已保留" in review["message"]

    # Stop at the launcher boundary and inspect the actual saved file passed to it.
    launch = Mock(return_value={"ready": True})
    monkeypatch.setattr(core, "start_run", launch)
    state_path = core.lab_state_dir(tmp_path) / "experiment-assistant" / review["id"] / "status.json"
    before_start = core.read_managed_json(state_path)
    def approve():
        card = review["action_proposal"]
        return assistant.decide_proposal(core, tmp_path, card["proposal_id"], {"id": review["id"]}, approve=True)

    started = approve()
    assert started["history"][-1]["text"].endswith("已启动。")
    saved = tmp_path / launch.call_args.args[1]["experiment"]
    assert saved.read_text() == review["preview"]
    assert target.read_bytes() == (PROJECT / base).read_bytes()

    # During preparation the launch YAML is available before the compiled recipe or archive.
    payload = launch.call_args.args[1]
    name = payload["run_name"]
    host = core.local_runs_dir(tmp_path) / name
    (host / "logs").mkdir(parents=True)
    job = dict(status="running", current_step="prepare", experiment=payload["experiment"])
    core.save_jobs(tmp_path, {"jobs": {name: job}})
    # Recover the interval between the launcher's job write and the assistant's status write.
    core.write_managed_json(state_path, dict(before_start, experiment=payload["experiment"]))
    for _ in range(2):
        recovered = approve()
        assert recovered["history"] == started["history"]
        assert recovered["run_name"] == name
    launch.assert_called_once()
    monkeypatch.setattr(core, "_run_execution", lambda *args: {"status": "running", "source": "job"})
    detail = core.describe_run(tmp_path, name)
    assert detail["phase"]["attempts_started"] == 0
    assert detail["config"]["max_attempts"] == 100
    assert detail["config"]["round_limit"] == 2

    # Once available the compiled recipe takes precedence over the launch inputs.
    compiled = host / "experiment/input/recipe.yaml"
    compiled.parent.mkdir(parents=True)
    config["num_epochs"] = 2
    compiled.write_text(yaml.safe_dump(recipe), encoding="utf-8")
    assert core.describe_run(tmp_path, name)["config"]["round_limit"] == 4


@pytest.mark.parametrize("managed", [True, False])
def test_swarm_directory_is_checked_before_enrollment_and_used_after_restart(tmp_path, monkeypatch, managed):
    from corsi.harness.jiuwenswarm.environment import SOURCES, _inputs

    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    core = lab.load_api().load_core()
    driver = AcpPlannerDriver(tmp_path, core)
    registry = Registry(tmp_path, core, lambda env: driver.planners(environment=env))
    root = tmp_path / "my env"
    venv = root / "venv" if managed else root
    binaries = venv / "bin"
    binaries.mkdir(parents=True)
    (venv / "pyvenv.cfg").touch()
    if managed:
        metadata = dict(
            inputs=_inputs(),
            backend="jiuwenswarm",
            packages=dict.fromkeys(SOURCES.values(), "fixture"),
            python_executable=str(binaries / "python"),
            source_dir=str(root / "sources/jiuwenswarm"),
        )
        (root / "backend.json").write_text(json.dumps(metadata))
    for name in ("python", "jiuwenswarm-app", "jiuwenswarm-acp"):
        (binaries / name).touch(mode=0o755)
    change = dict(id="jiuwenswarm", revision="", planner_environment=str(root))
    checked = registry.change(dict(change, action="check"))
    assert checked["checked_environment"] == str(root)
    assert checked["checked_roles"] == ["planner", "target", "worker"]
    assert not next(row for row in checked["items"] if row["id"] == "jiuwenswarm")["connected"]
    assert checked["checked_version"] == ("fixture" if managed else "")
    assert not (core.models.directory(tmp_path) / "harnesses.json").exists()
    registered = registry.change(dict(change, action="connect"))
    swarm = next(item for item in registered["items"] if item["id"] == "jiuwenswarm")
    assert swarm["ready"] == ["planner", "target", "worker"]
    restarted = Registry(tmp_path, core, lambda env: driver.planners(environment=env))
    for role in ("planner", "target", "worker"):
        restarted.require(role, "jiuwenswarm")
    assert restarted.validate_experiment({"target": {"backend": "jiuwenswarm"}}) == str(binaries)
    assert restarted.validate_experiment(
        {"target": {"backend": "liteagent"}, "worker": {"backend": "jiuwenswarm"}}
    ) == str(binaries)
    handle = RuntimeHandle("jiuwenswarm", SpawnSpec(("jiuwenswarm-acp",)), tmp_path)
    provider = AsyncMock()
    provider.start.return_value = handle
    factory = Mock(return_value=provider)
    monkeypatch.setattr(acp_planner, "JiuwenSwarmRuntimeProvider", factory)
    monkeypatch.setattr(driver, "_resolve_model_env", lambda *_: {})
    host = AsyncMock()
    session = acp_planner._ManagedSession("job", "jiuwenswarm", "", tmp_path, host)
    asyncio.run(driver._open_session(session, {}))
    factory.assert_called_once()
    assert factory.call_args.kwargs["force_init"] is False
    mcp = factory.call_args.kwargs["mcp_server"]
    assert mcp.name == "corsi-lab-planner" and mcp.transport == "stdio"
    assert mcp.command[-4:] == ("--workspace", str(tmp_path.resolve()), "--root", str(driver.root))
    assert not host.start.await_args.kwargs["extra_mcp_servers"]
    provider.start.assert_awaited_once_with(working_dir=tmp_path, model_env={}, bin_dir=binaries)
    assert host.start.await_args.kwargs["inject_corsi_mcp"] is False
    asyncio.run(session.close())
    provider.stop.assert_awaited_once_with(handle)
    (binaries / "jiuwenswarm-acp").unlink()
    assert not next(item for item in restarted.view()["items"] if item["id"] == "jiuwenswarm")["ready"]
    with pytest.raises(acp_planner.PlanningError, match="jiuwenswarm-acp"):
        asyncio.run(driver._open_session(session, {}))
    (core.models.directory(tmp_path) / "harnesses.json").write_text("{", encoding="utf-8")
    with pytest.raises(acp_planner.PlanningError, match="harnesses.json"):
        asyncio.run(driver._open_session(session, {}))
    provider.start.assert_awaited_once()
    driver.close()


@pytest.mark.parametrize("patch", [dict(id="codex"), dict(confirm=False), dict(directory="/tmp"), dict(revision="stale")])
def test_managed_swarm_rejects_invalid_request_before_setup(tmp_path, monkeypatch, patch):
    from corsi.lab import harnesses

    core = lab.load_api().load_core()
    registry = Registry(tmp_path, core, lambda env: {})
    setup = Mock()
    monkeypatch.setattr(harnesses, "setup_environment", setup)
    request = dict(id="jiuwenswarm", action="install", revision="", confirm=True)
    with pytest.raises(ValueError):
        registry.change({**request, **patch})
    setup.assert_not_called()


@pytest.mark.parametrize("reused", [True, False])
def test_managed_swarm_install_only_registers_verified_fixed_directory(tmp_path, monkeypatch, reused):
    from corsi.lab import harnesses

    root = tmp_path / "managed"
    monkeypatch.setattr(harnesses, "managed_swarm", lambda: root)
    core = lab.load_api().load_core()
    driver = AcpPlannerDriver(tmp_path, core)
    registry = Registry(tmp_path, core, lambda env: driver.planners(environment=env))
    setup = Mock(return_value={"reused": reused})
    monkeypatch.setattr(harnesses, "setup_environment", setup)
    request = dict(id="jiuwenswarm", action="install", revision="", confirm=True)
    with pytest.raises(ValueError, match="虚拟环境"):
        registry.change(request)
    assert registry.revision() == ""
    binaries = root / "bin"
    binaries.mkdir(parents=True)
    (root / "pyvenv.cfg").touch()
    for name in ("python", "jiuwenswarm-app", "jiuwenswarm-acp"):
        (binaries / name).touch(mode=0o755)
    result = registry.change(request)
    setup.assert_called_with(root)
    assert result["reused"] is reused
    item = next(row for row in result["items"] if row["id"] == "jiuwenswarm")
    assert item["connected"] and item["ready"] == ["planner", "target", "worker"]
    assert item["planner_environment"] == str(root)
    driver.close()
