# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the experiment assistant through the same API as the plugin page."""

import importlib.util
import json
import time

import pytest
import yaml

from tests.support.paths import PROJECT

ENDPOINT = "/api/experiment-assistant"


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

    def request(verb, **payload):
        return api.dispatch(verb, ENDPOINT, body=payload, default_root=str(root))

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

    return root, launches, request, agent_returns


def test_template_card_inherits_operators_only_on_first_turn(lab):
    _, launches, _, agent_returns = lab
    base = "examples/swebench/pilot.yaml"
    plan = {"base": base, "max_attempts": 3, "operators": {"gate": "wrong.GEPAPopulationAdmissionGate"}}
    reviewed = agent_returns(plan, template_path=base)
    assert reviewed["status"] == "review", reviewed
    assert "wrong." not in reviewed["preview"]
    revised = agent_returns(plan, previous=reviewed)
    assert revised["status"] == "failed" and "未知算子" in revised["message"]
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
    started = request("POST", action="start", id=reviewed["id"], confirm=True)
    assert started["status"] == "started", started
    assert launches[0]["confirm"] and not launches[0]["dry_run"]
    assert launches[0]["run_name"] == started["run_name"]
    again = request("POST", action="start", id=reviewed["id"], confirm=True)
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
    rejected = request("POST", action="start", id=reviewed["id"], confirm=True)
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
    old = request("POST", action="start", id=original["id"], revision=1, confirm=True)
    assert not old["success"] and not launches
    started = request("POST", action="start", id=revised["id"], revision=2, confirm=True)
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
    assert not request("POST", action="start", id=review["id"], revision=1, confirm=True)["success"]
    assert not launches
    started = request("POST", action="start", id=review["id"], revision=2, confirm=True)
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
    assert not request("POST", action="start", id=review["id"], revision=1, confirm=True)["success"]
    assert not launches
