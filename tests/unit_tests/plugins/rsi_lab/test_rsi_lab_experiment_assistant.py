# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the experiment assistant through the same API as the plugin page."""

import importlib.util
import json
import threading
import time

import pytest
import yaml

from tests.support.paths import PROJECT

ENDPOINT = "/api/experiment-assistant"


def decide(request, review, decision="approve", **fields):
    proposal = review["action_proposal"]["proposal_id"]
    return request("POST", path=f"/api/assistant/proposals/{proposal}/{decision}", id=review["id"], **fields)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    root = repo
    (root / "corsi").mkdir(parents=True)
    experiment = root / "examples/swebench/pilot.yaml"
    experiment.parent.mkdir(parents=True)
    experiment.write_text(
        yaml.safe_dump(
            {
                "name": "searchqa-pilot",
                "target": {"kind": "agent", "backend": "liteagent"},
                "evaluation": {
                    "benchmark": {
                        "use": "searchqa",
                        "variant": "skillopt-hard-f1",
                        "config": {"counts": {"train": 8, "val": 4, "test": 4}},
                    }
                },
                "loop": {"max_attempts": 3, "budget": {"token_limit": 10000}},
            }
        ),
        encoding="utf-8",
    )
    paper = root / "examples/paper"
    paper.mkdir(parents=True)
    (paper / "draft.tex").write_text("Paper", encoding="utf-8")
    (paper / "rsi-lab-artifact.yaml").write_text('title: "Paper refinement"\n', encoding="utf-8")
    (paper / "recipe.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "paper",
                "target": {"kind": "workspace", "source": ".", "include": ["draft.tex"]},
                "scope": {"editable": ["draft.tex"]},
                "loop": {"max_attempts": 3},
            }
        ),
        encoding="utf-8",
    )
    for skill in ("corsi-experiment", "corsi-adapter"):
        folder = repo / ".agents/skills" / skill
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(skill, encoding="utf-8")

    spec = importlib.util.spec_from_file_location(
        "rsi_lab_api_assistant_test", PROJECT / "plugins/rsi-lab/tools/rsi_lab_api.py"
    )
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    launches = []

    def launch(path, payload):
        launches.append(payload)
        return {"success": True}

    monkeypatch.setattr(api.load_core(), "start_run", launch)
    monkeypatch.setattr(api.load_core(), "_check_yaml_schema", lambda *args, **kwargs: {})

    def request(verb, *, path=ENDPOINT, **payload):
        return api.dispatch(verb, path, body=payload, default_root=str(root))

    def agent_returns(plan, previous=None, **options):
        def native(directory, port, *, action="run"):
            assert port == 19000
            workspace = directory / "workspace"
            assert (workspace / ".agents/skills/corsi-experiment/SKILL.md").is_file()
            data = json.loads((workspace / "catalog.json").read_text(encoding="utf-8"))
            assert {"examples/swebench/pilot.yaml", "artifact:paper"} == {row["path"] for row in data["templates"]}
            text = (directory / "request.txt").read_text(encoding="utf-8")
            if previous is None:
                assert action == "run" and "测试请求" in text
                (directory / "native-session.json").write_text(
                    json.dumps({"project_id": "test-project", "session_id": "test-session"}),
                    encoding="utf-8",
                )
                output = "plan.json"
            else:
                assert action == "revise" and directory.name == previous["id"] and "改轮数" in text
                output = f"plan-v{previous['revision'] + 1}.json"
                assert output in text
            (workspace / output).write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            return 0

        monkeypatch.setattr(api._dataset_module(), "launch_native_chat", native)
        initial = (
            request("POST", action="plan", prompt="测试请求：计划跑一轮。", **options)
            if previous is None
            else request(
                "POST",
                action="plan",
                prompt="改轮数为两轮",
                id=previous["id"],
                revision=previous["revision"],
            )
        )
        assert initial["status"] == "planning", initial
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            result = request("GET", id=initial["id"])
            assert result["success"], result
            if result["status"] != "planning":
                return result
            time.sleep(0.02)
        pytest.fail("assistant did not finish planning")

    request.core = api.load_core()
    request.api = api
    return root, launches, request, agent_returns


def test_gateway_history_lists_only_projects_connected_by_this_identity(lab):
    root, _, request, agent_returns = lab
    other = root.parent / "another"
    (other / "corsi").mkdir(parents=True)
    (other / "examples").mkdir()
    identity = request.core.models.owner
    token = identity.set("workswarm:alice")
    try:
        # Reconnect the original project before listing history.
        for folder in (root, other, root):  # test-lint: allow-loop
            assert request("GET", path="/api/bootstrap", light="1", root=str(folder))["success"]
        first = agent_returns({"base": "examples/swebench/pilot.yaml", "max_attempts": 1})
        listed = request("GET", path="/api/assistant/threads", root=str(other))
        assert [p["workspace_root"] for p in listed["projects"]] == [str(root), str(other)]
        assert [t["thread_id"] for t in listed["threads"]] == [first["id"]]
        assert not request("GET", id=first["id"], root=str(other))["success"]
        identity.set("workswarm:bob")
        bob = request("GET", path="/api/assistant/threads", root=str(other))
        assert [p["workspace_root"] for p in bob["projects"]] == [str(other)]
        assert not bob["threads"]
        assert not request("GET", id=first["id"])["success"]
    finally:
        identity.reset(token)
    assert not request.core.models.storage.workspaces()


def test_desktop_polling_keeps_only_per_turn_tool_counts_in_history(lab, monkeypatch):
    root, _, request, _ = lab
    ready, finish = threading.Event(), threading.Event()
    core = request.core

    def native(directory, port, *, action="run"):
        first = action == "run"
        receipt = dict(project_id="p", session_id="s", tool_calls=3 if first else 4, arguments="private-tools")
        core.write_managed_json(directory / "native-session.json", receipt)
        ready.set()
        assert finish.wait(10)
        name = "plan.json" if first else "plan-v2.json"
        core.write_managed_json(directory / "workspace" / name, dict(question="请选择预算"))
        return 0

    monkeypatch.setattr(request.api._dataset_module(), "launch_native_chat", native)
    identity = core.models.owner
    token = identity.set("workswarm:alice")
    options = {}
    try:
        # Reset counts between consecutive turns.
        for revision, count in [(1, 3), (2, 1)]:  # test-lint: allow-loop
            ready.clear()
            finish.clear()
            created = request("POST", action="plan", prompt="核对方案", **options)
            job = created["id"]
            assert ready.wait(5)
            view = request("GET", id=job, after_seq=0)
            last = view["conversation_events"][-1]
            assert last["kind"] == "tool_step"
            assert last["payload"]["steps"][0]["label"] == f"WorkSwarm 调用工具 {count} 次"
            assert "private-tools" not in str(view)
            assert request("GET", id=job, after_seq=view["last_seq"])["conversation_events"] == []
            finish.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and request("GET", id=job)["status"] == "planning":
                time.sleep(0.02)
            store = core.models.storage.AssistantStore(root, identity.get())
            replies = [entry for entry in store.history(job) if entry["role"] == "assistant"]
            assert len(replies) == revision
            assert replies[-1]["steps"][0]["status"] == "done"
            assert replies[-1]["steps"][0]["label"] == f"WorkSwarm 调用工具 {count} 次"
            options = dict(id=job, revision=revision)
    finally:
        finish.set()
        identity.reset(token)


def test_plugin_cannot_claim_a_receipt_without_a_gateway_owner(lab):
    root, launches, request, agent_returns = lab
    review = agent_returns({"base": "examples/swebench/pilot.yaml", "max_attempts": 1})
    core = request.core
    path = core.lab_state_dir(root) / "experiment-assistant" / review["id"] / "status.json"
    state = core.read_managed_json(path)
    state.pop("owner")
    core.write_managed_json(path, state)
    identity = core.models.owner
    token = identity.set("workswarm:other")
    try:
        assert not request("GET", id=review["id"])["success"]
        assert not decide(request, review)["success"]
    finally:
        identity.reset(token)
    assert not launches
    assert request("GET", id=review["id"])["action_proposal"]["status"] == "pending"


def test_template_card_inherits_operators_only_on_first_turn(lab):
    _, launches, _, agent_returns = lab
    base = "examples/swebench/pilot.yaml"
    plan = {"base": base, "max_attempts": 3, "operators": {"gate": "wrong.GEPAPopulationAdmissionGate"}}
    reviewed = agent_returns(plan, template_path=base)
    assert reviewed["status"] == "review", reviewed
    assert "wrong." not in reviewed["preview"]
    revised = agent_returns(plan, previous=reviewed)
    assert revised["status"] == "review" and "未知算子" in revised["message"]
    assert revised["preview"] == reviewed["preview"] and "已保留" in revised["message"]
    assert not launches


def test_template_card_rejects_substitution(lab):
    _, launches, _, agent_returns = lab
    result = agent_returns({"base": "artifact:paper", "max_attempts": 1}, template_path="examples/swebench/pilot.yaml")
    assert result["status"] == "failed" and "模板" in result["message"]
    assert not launches


def test_hosted_assistant_does_not_accept_standalone_planner_options(lab, monkeypatch):
    api_mod = pytest.importorskip("corsi.lab.tools.rsi_lab_api")
    _, launches, request, _ = lab
    result = request("POST", action="plan", prompt="规划实验", planner_runtime="liteagent")
    assert not result["success"] and "宿主" in result["error"]

    def launch(directory, gateway_port, *, action="run"):
        raise AssertionError("hosted launcher must not be called when standalone planner options are supplied")

    direct = api_mod.dispatch(
        "POST",
        ENDPOINT,
        body={"action": "plan", "prompt": "规划实验", "planner_runtime": "liteagent"},
        default_root=str(lab[0]),
        native_agent=launch,
    )
    assert not direct["success"] and "宿主" in direct["error"]
    assert not launches


@pytest.mark.parametrize("base,target", [("examples/swebench/pilot.yaml", "harness"), ("artifact:paper", "artifact")])
def test_only_a_reviewed_assistant_plan_can_launch(lab, base, target):
    root, launches, request, agent_returns = lab
    reviewed = agent_returns({"base": base, "max_attempts": 1, "token_limit": 25000})
    assert reviewed["status"] == "review", reviewed
    assert reviewed["summary"]["optimization_object"] == target
    assert reviewed["summary"]["max_attempts"] == 1
    assert reviewed["summary"]["token_limit"] == 25000
    if target == "harness":
        assert reviewed["summary"]["target"] == "liteagent"
        assert "scope" not in reviewed["summary"]
    else:
        assert "target" not in reviewed["summary"]
        assert reviewed["summary"]["scope"] == "可编辑：draft.tex"
    assert "worker" not in reviewed["summary"]
    assert "max_attempts: 1" in reviewed["preview"]
    assert not launches
    assert not list((root / "examples/swebench").glob("rsi-lab-*.yaml"))
    assert not request("POST", action="start", id=reviewed["id"])["success"]
    assert not request("POST", action="start", id=reviewed["id"], confirm=True)["success"]
    assert not launches
    started = decide(request, reviewed)
    assert started["status"] == "started", started
    assert launches[0]["confirm"] and not launches[0]["dry_run"]
    assert launches[0]["run_name"] == started["run_name"]
    again = decide(request, reviewed)
    assert started == again
    assert len(launches) == 1


def test_review_distinguishes_execution_worker_from_target_and_freezes_on_revision(lab):
    root, launches, _, agent_returns = lab
    base = "examples/swebench/pilot.yaml"
    experiment = root / base
    config = yaml.safe_load(experiment.read_text(encoding="utf-8"))
    config["target"]["backend"] = "jiuwenswarm"
    config["worker"] = {"backend": "liteagent", "api_key_env": "PRIVATE_WORKER_KEY"}
    config["scope"] = {"editable": ["prompt", "skill"], "readonly": ["config"]}
    config["orchestrator"] = {"use": "ahe"}
    experiment.write_text(yaml.safe_dump(config), encoding="utf-8")

    reviewed = agent_returns({"base": base, "max_attempts": 1})
    summary = reviewed["summary"]
    assert summary["target"] == summary["backend"] == "jiuwenswarm"
    assert summary["worker"] == "liteagent"
    assert summary["scope"] == "可编辑：prompt、skill"
    assert "PRIVATE_WORKER_KEY" not in json.dumps(summary)

    frozen = agent_returns({"base": base, "max_attempts": 0}, reviewed)
    assert frozen["summary"]["target"] == "jiuwenswarm"
    assert frozen["summary"]["scope"] == "冻结评估（不可编辑）"
    assert "worker" not in frozen["summary"]
    assert not launches


def test_recipe_review_uses_explicit_bindings_and_narrowed_scope(lab):
    root, launches, _, agent_returns = lab
    recipe = root / "examples/paper/recipe.yaml"
    config = yaml.safe_load(recipe.read_text(encoding="utf-8"))
    paper = yaml.safe_load((PROJECT / "examples/paper_refinement/recipe.yaml").read_text(encoding="utf-8"))
    config["target"]["adapter"] = paper["target"]["adapter"]
    config["worker"] = paper["worker"]
    config["scope"]["editable"] = ["*.tex"]
    recipe.write_text(yaml.safe_dump(config), encoding="utf-8")

    reviewed = agent_returns({"base": "artifact:paper", "max_attempts": 1, "editable_paths": ["draft.tex"]})
    summary = reviewed["summary"]
    assert summary["target"] == "PaperSnapshotTarget"
    assert summary["worker"] == "AgentCoreClient"
    assert summary["scope"] == "可编辑：draft.tex"
    assert "CORSI_MODEL_API_KEY" not in json.dumps(summary)
    assert "api.example.invalid" not in json.dumps(summary)
    assert not launches


def test_review_does_not_infer_worker_from_model_settings_or_copy_large_scopes(lab):
    root, _, _, agent_returns = lab
    base = "examples/swebench/pilot.yaml"
    experiment = root / base
    config = yaml.safe_load(experiment.read_text(encoding="utf-8"))
    config["worker"] = {"model_env": "WORKER_MODEL_NAME", "api_key_env": "PRIVATE_WORKER_KEY"}
    config["scope"] = {"editable": [f"skills/task-{index}/SKILL.md" for index in range(20)]}
    experiment.write_text(yaml.safe_dump(config), encoding="utf-8")

    reviewed = agent_returns({"base": base, "max_attempts": 1})
    assert "worker" not in reviewed["summary"]
    assert reviewed["summary"]["scope"] == "20 条可编辑规则"
    assert "PRIVATE_WORKER_KEY" not in json.dumps(reviewed["summary"])


def test_review_handles_evaluation_flow_empty_scope_client_worker_and_secret_guard(lab):
    root, _, _, agent_returns = lab
    base = "examples/swebench/pilot.yaml"
    experiment = root / base
    config = yaml.safe_load(experiment.read_text(encoding="utf-8"))
    config["target"]["backend"] = "jiuwenswarm-source"
    config["worker"] = {"client": {"name": "AgentClient"}}
    config["scope"] = {"editable": []}
    experiment.write_text(yaml.safe_dump(config), encoding="utf-8")

    reviewed = agent_returns({"base": base, "max_attempts": 1})
    assert reviewed["summary"]["target"] == "jiuwenswarm-source"
    assert reviewed["summary"]["worker"] == "AgentClient"
    assert reviewed["summary"]["scope"] == "无可编辑项"

    config["orchestrator"] = {"use": "evaluation"}
    config["scope"] = {"editable": ["prompts/system.md"]}
    experiment.write_text(yaml.safe_dump(config), encoding="utf-8")
    evaluated = agent_returns({"base": base, "max_attempts": 1}, reviewed)
    assert evaluated["summary"]["scope"] == "冻结评估（不可编辑）"
    assert "worker" not in evaluated["summary"]

    config["orchestrator"] = {"use": "default"}
    config["target"]["backend"] = "invalid:backend/value"
    config["worker"] = {"backend": "https://secret.example/v1", "api_key_env": "sk-secret-worker"}
    config["scope"] = {"editable": ["token=sk-secret-scope"]}
    experiment.write_text(yaml.safe_dump(config), encoding="utf-8")
    guarded = agent_returns({"base": base, "max_attempts": 1}, evaluated)
    assert "target" not in guarded["summary"]
    assert guarded["summary"]["backend"] is None
    assert "invalid:backend/value" not in json.dumps(guarded["summary"])
    assert "worker" not in guarded["summary"]
    assert guarded["summary"]["scope"] == "1 条可编辑规则"
    assert "sk-secret-worker" not in json.dumps(guarded["summary"])
    assert "sk-secret-scope" not in json.dumps(guarded["summary"])
    assert "secret.example" not in json.dumps(guarded["summary"])

    recipe = root / "examples/paper/recipe.yaml"
    recipe_cfg = yaml.safe_load(recipe.read_text(encoding="utf-8"))
    recipe_cfg["target"]["adapter"] = {"name": "sk-secret-adapter"}
    recipe.write_text(yaml.safe_dump(recipe_cfg), encoding="utf-8")
    guarded_recipe = agent_returns({"base": "artifact:paper", "max_attempts": 1}, guarded)
    assert "target" not in guarded_recipe["summary"]
    assert "sk-secret-adapter" not in json.dumps(guarded_recipe["summary"])


def test_changes_to_the_template_require_a_new_review(lab):
    root, launches, request, agent_returns = lab
    reviewed = agent_returns({"base": "examples/swebench/pilot.yaml", "max_attempts": 1})
    experiment = root / "examples/swebench/pilot.yaml"
    config = yaml.safe_load(experiment.read_text(encoding="utf-8"))
    config["loop"]["budget"]["token_limit"] = 20000
    experiment.write_text(yaml.safe_dump(config), encoding="utf-8")
    rejected = decide(request, reviewed)
    assert not rejected["success"] and "已变化" in rejected["error"]
    assert not launches


def test_feedback_reuses_the_native_task_and_invalidates_the_old_review(lab):
    _, launches, request, agent_returns = lab
    original = agent_returns({"base": "examples/swebench/pilot.yaml", "max_attempts": 1})
    assert original["can_revise"]
    revised = agent_returns({"base": "examples/swebench/pilot.yaml", "max_attempts": 2}, original)
    assert revised["id"] == original["id"]
    assert revised["revision"] == 2
    assert revised["summary"]["max_attempts"] == 2
    old = decide(request, original)
    assert not old["success"] and not launches
    started = decide(request, revised)
    assert started["status"] == "started"
    assert launches[0]["run_name"].endswith("-v2")


def _connections(root):
    from corsi.lab.server import load_api

    def save(config):
        return load_api().dispatch("POST", "/api/settings", body={"model_config": config}, default_root=str(root))

    profiles = [
        dict(id=name, name=name, model=f"{name}-model", base_url=f"http://127.0.0.1:{port}/v1", api_key=f"dummy-{name}")
        for port, name in enumerate(("planner", "target", "worker"), 14001)
    ]
    roles = {name: dict(profile=name) for name in ("planner", "worker")}
    result = save(dict(profiles=profiles, roles=roles, default_id="target", revision=""))
    assert result["success"], result
    assert "dummy-" not in json.dumps(result)
    return save, result["model_config"]


def test_role_binding_revises_and_freezes_only_the_selected_connections(lab):
    from corsi.lab.acp_planner import AcpPlannerDriver
    from corsi.lab.server import load_api

    root, launches, request, agent_returns = lab
    base = "examples/swebench/pilot.yaml"
    template = yaml.safe_load((root / base).read_text(encoding="utf-8"))
    template["worker"] = {"backend": "liteagent"}
    (root / base).write_text(yaml.safe_dump(template), encoding="utf-8")
    save, config = _connections(root)
    core = load_api().load_core()
    driver = AcpPlannerDriver(root, core)
    try:
        assert driver._resolve_model_env("liteagent", "", {})["OPENAI_MODEL"] == "planner-model"
    finally:
        driver.close()
    assert core.models.selected(core.models.read(root), "worker")["model"] == "worker-model"
    review = agent_returns(dict(base=base, max_attempts=2))
    assert review["status"] == "review", review
    assert review["roles"]["target"]["model"] == "target-model"
    assert review["roles"]["worker"]["model"] == "worker-model"
    assert "dummy-" not in json.dumps(review)
    assert "WORKER_API_KEY" in review["preview"]
    change = dict(action="role", role="worker", backend="liteagent", id=review["id"], revision=1)
    assert not request("POST", **change, profile="unknown")["success"]
    updated = request("POST", **change, profile="target")
    assert updated["revision"] == 2 and updated["roles"]["worker"]["model"] == "target-model"
    assert not decide(request, review)["success"]
    assert not launches
    started = decide(request, updated)
    assert started["status"] == "started", started
    models = load_api().load_core().models
    assert launches[0]["role_profiles"] == {"worker": "target"}
    env = models.run_environment(root, launches[0], yaml.safe_load(updated["preview"]), False)
    text = env.read_text(encoding="utf-8")
    assert "WORKER_API_KEY=dummy-target" in text and "dummy-planner" not in text and "dummy-worker" not in text
    assert save(config)["success"]
    assert env.read_text(encoding="utf-8") == text
    assert not save(config)["success"]


def test_split_worker_reaches_the_broker_without_planner_credentials(lab):
    from dotenv import dotenv_values

    from corsi.lab.server import load_api

    root, _, _, _ = lab
    save, config = _connections(root)
    models = load_api().load_core().models
    experiment = yaml.safe_load((PROJECT / "examples/searchqa/recipe.yaml").read_text(encoding="utf-8"))
    experiment["worker"] = {"backend": "liteagent"}
    models.bind_experiment(root, experiment, {})
    path = models.run_environment(root, {}, experiment, False)
    assert not path.exists()
    path = models.run_environment(root, dict(confirm=True, dry_run=False), experiment, False)
    values = dotenv_values(path)
    assert values["MODEL_NAME"] == "target-model"
    assert values["OPENAI_BASE_URL"] == "http://127.0.0.1:14002/v1"
    assert values["OPENAI_API_KEY"] == "dummy-target"
    assert values["WORKER_MODEL_NAME"] == "worker-model"
    assert values["WORKER_BASE_URL"] == "http://127.0.0.1:14003/v1"
    assert values["WORKER_API_KEY"] == "dummy-worker"
    assert "dummy-planner" not in path.read_text(encoding="utf-8")


def test_connection_change_requires_new_review_and_never_reuses_key_on_new_host(lab):
    root, launches, request, agent_returns = lab
    save, config = _connections(root)
    review = agent_returns(dict(base="examples/swebench/pilot.yaml", max_attempts=0))
    assert "worker" not in review["roles"]
    profile = config["profiles"][1]
    profile["base_url"] = "http://localhost:15000/v1"
    assert not save(config)["success"]
    profile["api_key"] = "dummy-replacement"
    assert save(config)["success"]
    assert not decide(request, review)["success"]
    assert not launches


def test_approval_rechecks_draft_without_a_refresh_and_rejects_replay(lab):
    root, launches, request, agent_returns = lab
    review = agent_returns({"base": "examples/swebench/pilot.yaml", "max_attempts": 1})
    draft = root / "local_runs/.rsi_lab/experiment-assistant" / review["id"] / "draft.yaml"
    draft.write_text("name: changed\n", encoding="utf-8")
    assert not decide(request, review)["success"]
    current = request("GET", id=review["id"])
    assert current["action_proposal"]["status"] == "superseded"
    draft.write_text(review["preview"], encoding="utf-8")
    assert not decide(request, review)["success"]
    assert not launches


def test_replacing_and_rejecting_cards_never_dispatches_a_run(lab):
    _, launches, request, agent_returns = lab
    first = agent_returns({"base": "artifact:paper", "max_attempts": 1})
    params = dict(path="/api/assistant/proposals", id=first["id"], action="start")
    assert not request("POST", **params, revision=0)["success"]
    second = request("POST", **params, revision=1, confirm=True)
    assert second["action_proposal"]["status"] == "pending"
    assert not decide(request, first)["success"]
    assert decide(request, second, "reject")["action_proposal"]["status"] == "rejected"
    assert not decide(request, second)["success"]
    assert request("GET", id=first["id"])["action_proposal"]["status"] == "rejected"
    assert not launches


@pytest.mark.parametrize("has_receipt", [False, True])
def test_interrupted_dispatch_reconciles_once_without_relaunch(lab, monkeypatch, has_receipt):
    _, launches, request, agent_returns = lab
    review = agent_returns({"base": "examples/swebench/pilot.yaml", "max_attempts": 1})

    def interrupt(*args, **kwargs):
        raise SystemExit("host exited")

    with monkeypatch.context() as patch:
        if has_receipt:
            patch.setattr(request.core.models.storage.AssistantStore, "finish", interrupt)
        else:
            patch.setattr(request.core, "start_run", interrupt)
        with pytest.raises(SystemExit, match="host exited"):
            decide(request, review)
    recovered = request("GET", id=review["id"])
    card = recovered["action_proposal"]
    if has_receipt:
        assert card["status"] == "executed" and recovered["status"] == "started"
        assert decide(request, review)["run_name"] == recovered["run_name"]
    else:
        assert card["status"] == "failed" and "不会自动重试" in card["failure_reason"]
        assert not decide(request, review)["success"]
    assert request("GET", id=review["id"])["action_proposal"] == card
    assert len(launches) == int(has_receipt)


def test_failed_approval_retains_explanation_and_can_never_be_replayed(lab):
    root, launches, request, agent_returns = lab
    review = agent_returns({"base": "examples/swebench/pilot.yaml", "max_attempts": 1})
    path = root / "examples/swebench/pilot.yaml"
    original = path.read_bytes()
    path.write_bytes(original + b"changed: true\n")
    assert not decide(request, review)["success"]
    card = request("GET", id=review["id"])["action_proposal"]
    assert card["status"] == "failed" and "模板" in card["failure_reason"]
    path.write_bytes(original)
    assert not decide(request, review)["success"]
    assert not launches


def test_draft_undo_is_bound_to_current_and_previous_yaml_and_never_modifies_runs(lab):
    root, launches, request, agent_returns = lab
    plan = {"base": "examples/swebench/pilot.yaml", "max_attempts": 1}
    first = agent_returns(plan)
    revised = agent_returns(dict(plan, max_attempts=2), previous=first)
    assert revised["can_undo"] and revised["changed_lines"]
    assert revised["draft_sha256"] != first["draft_sha256"]
    assert not decide(request, first)["success"]
    params = dict(path="/api/assistant/drafts/undo", id=first["id"], revision=revised["revision"])
    assert not request("POST", **params, base_sha256=first["draft_sha256"])["success"]
    params["base_sha256"] = revised["draft_sha256"]
    restored = request("POST", **params)
    assert restored["preview"] == first["preview"]
    assert restored["revision"] > revised["revision"] and not restored["can_undo"]
    assert restored["action_proposal"]["proposal_id"] != first["action_proposal"]["proposal_id"]
    assert not decide(request, revised)["success"]
    assert not launches
    started = decide(request, restored)
    assert started["status"] == "started" and len(launches) == 1
    assert not request("POST", **dict(params, revision=started["revision"]))["success"]


def test_changed_backup_cannot_be_restored(lab):
    root, launches, request, agent_returns = lab
    plan = {"base": "artifact:paper", "max_attempts": 1}
    first = agent_returns(plan)
    revised = agent_returns(dict(plan, max_attempts=2), previous=first)
    directory = root / "local_runs/.rsi_lab/experiment-assistant" / first["id"]
    (directory / "previous.yaml").write_text("name: tampered", encoding="utf-8")
    result = request(
        "POST",
        path="/api/assistant/drafts/undo",
        id=first["id"],
        revision=revised["revision"],
        base_sha256=revised["draft_sha256"],
    )
    assert not result["success"]
    assert (directory / "draft.yaml").read_text(encoding="utf-8") == revised["preview"]
    assert not launches


@pytest.mark.parametrize("action", ["stop", "resume"])
def test_control_proposal_binds_only_the_frozen_run_and_dispatches_once(lab, monkeypatch, action):
    root, launches, request, agent_returns = lab
    review = agent_returns({"base": "examples/swebench/pilot.yaml", "max_attempts": 1})
    started = decide(request, review)
    name = started["run_name"]
    saved = root / "local_runs" / name / "input/resolved-experiment.yaml"
    saved.parent.mkdir(parents=True)
    saved.write_text("name: frozen", encoding="utf-8")
    controls = []
    job = dict(run_name=name, started_at="first", experiment=launches[0]["experiment"])
    detail = dict(status="running" if action == "stop" else "failed", resume_available=action == "resume")

    def describe(workspace, run_name, *, read_only):
        assert workspace == root and run_name == name and read_only
        return dict(detail, job=job)

    monkeypatch.setattr(request.core, "read_jobs", lambda workspace: dict(jobs={name: job}))
    monkeypatch.setattr(request.core, "describe_run", describe)

    def control(workspace, payload):
        assert workspace == root
        controls.append(payload if action == "stop" else payload["name"])
        return dict(success=True)

    monkeypatch.setattr(request.core, action + "_run", control)
    params = dict(
        path="/api/assistant/proposals",
        id=started["id"],
        revision=started["revision"],
        action=action,
        name="another-run",
        confirm=True,
    )
    first = request("POST", **params)
    assert first["action_proposal"]["experiment_id"] == name
    saved.write_text("name: changed", encoding="utf-8")
    assert not decide(request, first)["success"]
    stale = request("POST", **params)
    job["started_at"] = "replacement"
    assert not decide(request, stale)["success"]
    pending = request("POST", **params)
    detail["stop_requested"] = True
    assert not decide(request, pending)["success"]
    assert not request("POST", **params)["success"]
    detail["stop_requested"] = False
    if action == "resume":
        detail["resume_available"] = "true"
        assert not request("POST", **params)["success"]
        detail["resume_available"] = True
        detail["recovery"] = dict(code="limit", message="运行预算已耗尽")
        assert not request("POST", **params)["success"]
        detail.pop("recovery")
    second = request("POST", **params)
    assert not controls
    for _ in range(2):
        result = decide(request, second, name="another-run")
        assert result["action_proposal"]["status"] == "executed"
    assert controls == [name] and len(launches) == 1


def test_new_discussion_uses_archived_auth_and_cannot_follow_reused_name(lab):
    root, _, request, _ = lab
    core = request.core
    assistant = request.api.load_experiment_assistant()
    name = "example"
    job = dict(run_name=name, experiment="recipe.yaml", host=True, status="failed", started_at="first")
    core.save_jobs(root, {"jobs": {name: job}})
    archive = core.run_directory(root, name)
    (archive / "input").mkdir(parents=True)
    (archive / "input/recipe.yaml").write_text("target: {kind: agent, backend: codex}\n", encoding="utf-8")
    (archive / "run").mkdir()
    (archive / "run/archive.jsonl").touch()
    expected = job["experiment_uid"]
    detail = request("GET", path="/api/run", name=name)
    assert detail["experiment_uid"] == expected
    params = dict(path="/api/assistant/proposals", run_name=name, experiment_uid=expected)
    assert not request("POST", action="stop", **params)["success"]
    assert not assistant.threads(core, root)["threads"]
    card = request("POST", action="resume", **params)
    assert card["success"] and card["control_only"] and card["experiment_uid"] == expected
    thread = card["id"]
    assert card["action_proposal"]["requires_host_auth_ack"]
    assert card["action_proposal"]["plan_summary"]["target"] == "codex"
    assert not decide(request, card)["success"]
    assert assistant.conversation_for_run(core, root, name)["id"] == thread
    replacement = {key: value for key, value in job.items() if key != "experiment_uid"}
    core.save_jobs(root, {"jobs": {name: dict(replacement, started_at="second")}})
    assert core.read_jobs(root)["jobs"][name]["experiment_uid"] == job["experiment_uid"]
    core.save_jobs(root, {"jobs": {}})
    core.save_jobs(root, {"jobs": {name: replacement}})
    assert replacement["experiment_uid"] != job["experiment_uid"]
    assert assistant.conversation_for_run(core, root, name) is None
    assert assistant.threads(core, root)["threads"][0]["bound_experiment_id"] is None
    # Both reads must reject the same stale binding.
    for path in ("/api/run", "/api/call-record"):  # test-lint: allow-loop
        stale = request("GET", path=path, name=name, experiment_uid=expected)
        assert stale["code"] == "EXPERIMENT_CHANGED"
    assert request("POST", action="resume", **params)["code"] == "EXPERIMENT_CHANGED"
    assert request("POST", action="plan", run_name=name, prompt="进展", experiment_uid=expected)["code"] == "EXPERIMENT_CHANGED"
    assert not request("POST", path=params["path"], id=thread, revision=1, action="resume")["success"]
    with pytest.raises(ValueError, match="原实验已移除"):
        assistant.bound_run(core, root, thread, 1)
    view = request("GET", id=thread)
    assert view["status"] == "archived"
    assert view["history"] == card["history"] and not view["can_chat"] and "run_name" not in view
