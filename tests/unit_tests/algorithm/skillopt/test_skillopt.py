"""SkillOpt plan boundaries, rejection memory and atomic resource changes."""

import json
from types import SimpleNamespace

import pytest

from corsi.adapters.worker.client import AgentClient
from corsi.algorithm.skillopt.config import PLAN, edit_budget, normalize_config
from corsi.algorithm.skillopt.operators.diagnose.skillopt_reflection import SkillOptDiagnose
from corsi.algorithm.skillopt.operators.optimize.skillopt_update import SkillOptOptimize
from corsi.contracts.models import DiagnoseInput, DiagnosisReport, EditTask, FileState, ScopeSpec, ScopeView
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.kernel.recipe import RecipeError, normalize_recipe
from corsi.orchestration.operator.optimize import skill_patch
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.support.liteagent_http import provider
from tests.unit_tests.orchestration.common.operators.resource_responses import Model, edit


def context(replies, records, **extra_config):
    cfg = dict(primary_metric="score")
    cfg.update(extra_config)
    return SimpleNamespace(
        llm=Model(replies),
        record=lambda k, v: records.setdefault(k, v),
        config=cfg,
    )


def test_invalid_config():
    config = dict(success_threshold=float("nan"))
    with pytest.raises(ValueError):
        normalize_config(config)


def test_fixed_strict_gate_and_skill_scope(recipe_config, tmp_path, configuration_checks):
    import yaml

    from tests.support.paths import PROJECT

    recipe_config["orchestrator"] = yaml.safe_load((PROJECT / "corsi/algorithm/skillopt/recipe.yaml").read_text())[
        "orchestrator"
    ]
    with pytest.raises(RecipeError, match="SkillOpt observes"):
        normalize_recipe(recipe_config, base_dir=tmp_path)
    recipe_config["scope"] = dict(editable=["skills/**"], readonly=[], no_access=[])
    resolved = normalize_recipe(recipe_config, base_dir=tmp_path)
    assert resolved.config["orchestrator"]["operators"]["gate"]["config"] == dict(strict=True)
    recipe_config["orchestrator"]["operators"]["gate"] = dict(use="simple_hillclimb_gate")
    with pytest.raises(RecipeError, match="fixed"):
        normalize_recipe(recipe_config, base_dir=tmp_path)


def test_fast_grouping_and_memory_exclude_grader_artifacts():
    report = dict(
        items=[
            dict(
                task_id="train",
                status="graded",
                scores=dict(score=0),
                calls=[dict(stage="grade", result=dict(output="PRIVATE"))],
            )
        ]
    )
    records = {}
    ctx = context(['{"edits":[]}'], records)
    req = DiagnoseInput(
        parent=ScopeView("root", {"skills/a.md": b"Rule"}),
        rollout=report,
        stage_notes=dict(
            phase="fast",
            meta_skill="lesson",
            step_buffer=(dict(action="reject"),),
        ),
    )
    diagnosis = SkillOptDiagnose().run(req, ctx)
    payload = json.loads(ctx.llm.requests[0]["messages"][1]["content"])
    assert payload["meta_skill"] == "lesson" and payload["step_buffer"] == [dict(action="reject")]
    assert "PRIVATE" not in json.dumps(ctx.llm.requests)
    assert json.loads(diagnosis.summary)["proposals"] == dict(failure=[], success=[])


def test_invalid_fast_patch_writes_nothing(tmp_path):
    edits = [edit(path="skills/hidden.md", content="outside Scope")]
    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "skillopt-test"))
    original = "Rule\n" + skill_patch.START + "\nKeep\n" + skill_patch.END
    root = store.save(build_snapshot({"skills/main.md": FileState(original.encode())}))
    scope = ScopeGuard(ScopeSpec(["skills/main.md"], [], []))
    diagnosis = DiagnosisReport(
        root.snapshot_id, json.dumps(dict(schema=PLAN, phase="fast", proposals=dict(failure=[edits], success=[])))
    )
    records = {}
    with store.edit(root, scope) as candidate:
        cfg = normalize_config({})
        SkillOptOptimize().edit(
            candidate,
            diagnosis,
            context([], records, merge_batch_size=cfg["merge_batch_size"], edit_budget=cfg["edit_budget"]),
        )
        assert candidate.read_bytes("skills/main.md") == original.encode()
    assert "invalid_patch" in records["skillopt-patch"]


def test_merge_and_rank_prioritize_failure_and_apply_bounded_patch(tmp_path):
    records = {}
    config = normalize_config(dict(edit_budget=1, merge_batch_size=2))
    edits = [edit(content="failure fix"), edit(content="success advice")]
    replies = [json.dumps(dict(edits=edits)), '{"selected_indices":[0]}']
    ctx = context(replies, records, merge_batch_size=config["merge_batch_size"], edit_budget=config["edit_budget"])
    data = dict(schema=PLAN, phase="fast", meta_skill="Keep grounded edits",
                proposals=dict(failure=[dict(edits=[edits[0]], reasoning="Shared failure pattern")],
                               success=[[edits[1]]]))
    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "skillopt-test"))
    root = store.save(build_snapshot({"skills/main.md": FileState(b"Rule")}))
    with store.edit(root, ScopeGuard(ScopeSpec(["skills/**"], [], []))) as candidate:
        SkillOptOptimize().edit(
            candidate,
            DiagnosisReport(root.snapshot_id, json.dumps(data)),
            ctx,
        )
        assert b"failure fix" in candidate.read_bytes("skills/main.md")
        assert b"success advice" not in candidate.read_bytes("skills/main.md")
    merge = json.loads(ctx.llm.requests[0]["messages"][1]["content"])
    assert merge["kind"] == "failure_first"
    assert merge["patches"][0]["reasoning"] == "Shared failure pattern"
    assert records["skillopt-patch"]["edits"][0]["content"] == "failure fix"
    assert all(json.loads(row["messages"][1]["content"])["meta_skill"] == "Keep grounded edits"
               for row in ctx.llm.requests)


def test_slow_and_meta_switches_are_independent():
    slow, meta, count = True, False, 1
    records = {}
    replies = [json.dumps(dict(meta_skill_content="optimizer memory"))] if meta else []
    replies += [json.dumps(dict(guidance={"skills/main.md": "long-term rule"}))] if slow else []
    ctx = context(replies, records, use_slow_update=slow, use_meta_skill=meta)
    req = DiagnoseInput(
        parent=ScopeView("root", {"skills/main.md": b"after"}),
        rollout={},
        stage_notes=dict(
            phase="slow",
            previous_files={"skills/main.md": "before"},
            comparison=(),
        ),
    )
    diagnosis = SkillOptDiagnose().run(req, ctx)
    assert len(ctx.llm.requests) == count
    data = json.loads(diagnosis.summary)
    assert ("guidance" in data) == slow
    assert data["meta_skill"] == ("optimizer memory" if meta else "")


def test_upstream_one_indexed_edit_schedule():
    mode, expected = "linear", [4, 3, 2, 2]
    config = normalize_config(dict(lr_scheduler=mode))
    assert [edit_budget(config, step, 4) for step in range(1, 5)] == expected
    assert edit_budget(config, 1, 1) == (999 if mode == "autonomous" else 4)


def test_reflection_separates_sources_before_minibatching_and_keeps_feedback():
    rows = [dict(task_id=str(i), status="graded", scores=dict(score=i % 2),
                 public_feedback=dict(reference_answers=["TRAIN REFERENCE"])) for i in range(6)]
    ctx = context(['{"edits":[]}'] * 2, {}, reflection_minibatch_size=3, seed=99, batch_seed=1043)
    req = DiagnoseInput(
        parent=ScopeView("root", {"skills/a.md": b"Rule"}),
        rollout=dict(items=rows),
        stage_notes=dict(phase="fast"),
    )
    SkillOptDiagnose().run(req, ctx)
    payloads = [json.loads(row["messages"][1]["content"]) for row in ctx.llm.requests]
    assert len(payloads) == 2  # splitting mixed groups first would make four calls
    assert {row["scores"]["score"] for row in json.loads(payloads[0]["evidence"])} == {0}
    assert {row["scores"]["score"] for row in json.loads(payloads[1]["evidence"])} == {1}
    assert "TRAIN REFERENCE" in payloads[0]["evidence"]
    assert "COMMON failure patterns" in ctx.llm.requests[0]["messages"][0]["content"]


def test_reflection_rejects_failed_liteagent_receipt(tmp_path, monkeypatch):
    fault, reason = "content_filter", "Model generation did not complete: content_filter"
    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "test"))
    root = store.save(build_snapshot({"skills/main.md": FileState(b"Initial")}))
    parent = store.view(root, ScopeGuard(ScopeSpec(["skills/**"])))
    train = dict(
        split="train",
        snapshot_id=root.snapshot_id,
        items=[dict(task_id="train-0", status="graded", scores={"correct": 0})],
    )
    records = {}
    # A valid patch makes the usage policy the only reason to reject this reply.
    patch = json.dumps(dict(edits=[edit()]))

    def transform(response):
        (choice,) = response["choices"]
        if fault == "missing_usage":
            response.pop("usage")
            choice["message"]["content"] = patch
        else:
            choice.update(finish_reason="content_filter", message={"role": "assistant", "content": None})

    with provider(transform=transform) as (llm, requests):
        monkeypatch.setenv("OPENAI_API_KEY", llm["api_key"])
        monkeypatch.setenv("OPENAI_BASE_URL", llm["base_url"])
        monkeypatch.setenv("WORKER_MODEL_NAME", "worker-test")
        client = AgentClient(
            model_env="WORKER_MODEL_NAME",
            model_api="chat_completions",
            max_turns=1,
            llm_max_retries=1,
        )
        ctx = context([], records)
        ctx.config["primary_metric"] = "correct"
        ctx.llm = client
        req = DiagnoseInput(
            parent=parent,
            rollout=train,
            stage_notes=dict(phase="fast"),
        )
        with pytest.raises(InvalidOperatorOutput, match=reason):
            SkillOptDiagnose().run(req, ctx)
    (request,) = requests
    assert request["model"] == "worker-test" and not request.get("tools")
    (receipt,) = [record for record in records.values() if "agent_usage" in record]
    assert receipt["agent_usage"]["call_count"] == 1
    assert not receipt["agent_usage"]["complete"]
    (worker_record,) = receipt["records"]
    (call,) = worker_record["raw_usage"]["model_calls"]
    assert call["status_code"] == 200 and call["error"] == reason
    assert call["finish_reason"] == ("stop" if fault == "missing_usage" else fault)
    (failure,) = [record for key, record in records.items() if key.endswith("-error")]
    assert failure["kind"] == "InvalidOperatorOutput"


def test_skillopt_optimize_generic_edit_task_fallback(tmp_path):
    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "skillopt-generic"))
    root = store.save(build_snapshot({"solver.py": FileState(b"def solve(): return 1\n")}))
    scope = ScopeGuard(ScopeSpec(["solver.py"], [], []))
    records = {}
    ctx = context([json.dumps({"solver.py": "def solve(): return 2\n"})], records)
    with store.edit(root, scope) as workspace:
        receipt = SkillOptOptimize().edit(
            workspace,
            EditTask(focus_paths=("solver.py",), instruction="Return 2 instead of 1"),
            ctx,
        )
        assert workspace.read_bytes("solver.py") == b"def solve(): return 2\n"
    assert receipt.changed_paths == ("solver.py",)
    assert records["skillopt-patch"]["changed_paths"] == ["solver.py"]


def test_skillopt_slow_phase_reads_previous_epoch_from_state():
    records = {}
    state = SimpleNamespace(
        view=lambda snap_id: ScopeView(snap_id, {"skills/main.md": b"from state"})
    )
    ctx = context(
        [json.dumps(dict(guidance={"skills/main.md": "keep rule"}))],
        records,
        use_slow_update=True,
        use_meta_skill=False,
    )
    ctx.state = state
    req = DiagnoseInput(
        parent=ScopeView("curr", {"skills/main.md": b"after"}),
        rollout={},
        stage_notes=dict(phase="slow", previous_epoch_id="prev", comparison=()),
    )
    diagnosis = SkillOptDiagnose().run(req, ctx)
    payload = json.loads(ctx.llm.requests[0]["messages"][1]["content"])
    assert payload["previous"] == {"skills/main.md": "from state"}
    assert json.loads(diagnosis.summary)["guidance"] == {"skills/main.md": "keep rule"}
