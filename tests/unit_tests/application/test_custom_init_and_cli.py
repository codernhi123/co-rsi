# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for `corsi init --template custom`, CLI flags, and external-orchestrator app paths."""

from __future__ import annotations

import ast
import importlib
import json
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from corsi.application import verify_experiment_pair
from corsi.application.command import _recipe
from corsi.application.evolution import compile_policy
from corsi.application.experiment import load_experiment, plan_experiment
from corsi.application.init import _package_name, init_project
from corsi.application.meta_agent import controller as meta_controller
from corsi.application.meta_agent import observation as meta_observation
from corsi.application.meta_agent.policy import PROMPT_PARAMETER
from corsi.application.plan import build_plan, format_plan_text
from corsi.cli.main import _ArgumentExit, _parser, _print_plan, _validate_args
from corsi.substrate.process.pythonpath import WorkspaceImportScope
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


def _imported_modules(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.add(node.module)
    return modules


def test_package_name_derivation():
    assert _package_name("my-exp") == "my_exp_rsi"
    assert _package_name("123-demo") == "ws_123_demo_rsi"
    assert _package_name("already_rsi") == "already_rsi"
    assert _package_name("class") == "class_rsi"
    pkg = _package_name("---99 foo/bar---")
    assert pkg.isidentifier()
    assert pkg.startswith("ws_")


def test_init_project_rejects_unknown_template(tmp_path: Path):
    with pytest.raises(ValueError, match="Unsupported init template"):
        init_project(tmp_path / "bad", template="unknown")


def test_init_project_agent_template_unchanged(tmp_path: Path):
    dest = tmp_path / "agent-proj"
    result = init_project(dest, backend="liteagent", preset="gepa")
    assert result["backend"] == "liteagent"
    assert result["preset"] == "gepa"
    assert sorted(result["files"]) == [".env.example", "README.md", "recipe.yaml"]
    doc = yaml.safe_load((dest / "recipe.yaml").read_text(encoding="utf-8"))
    assert doc["target"]["kind"] == "agent"
    assert "pythonpath" not in doc


def test_init_project_custom_template_structure_sdk_plan_and_evaluator(tmp_path: Path):
    dest = tmp_path / "my-exp"
    result = init_project(dest, template="custom")

    assert result["template"] == "custom"
    assert result["package"] == "my_exp_rsi"
    assert not (dest / "pyproject.toml").exists()

    expected = {
        ".env.example",
        "README.md",
        "recipe.yaml",
        "seed/solution.py",
        "benchmarks/evaluator.py",
        "my_exp_rsi/__init__.py",
        "my_exp_rsi/operators.py",
        "my_exp_rsi/orchestrator.py",
    }
    assert expected.issubset(set(result["files"]))

    env_text = (dest / ".env.example").read_text(encoding="utf-8")
    assert "CORSI_MODEL_API_KEY" in env_text
    readme_text = (dest / "README.md").read_text(encoding="utf-8")
    for token in ("corsi plan", "corsi doctor", "--components", "corsi run", "--audit-final", "--resume", "report"):
        assert token in readme_text

    # Only corsi.orchestration.sdk (and stdlib) may be imported by generated extension code.
    import_sets = {
        rel: {m for m in _imported_modules(dest / rel) if m == "corsi" or m.startswith("corsi.")}
        for rel in ("my_exp_rsi/operators.py", "my_exp_rsi/orchestrator.py")
    }
    assert import_sets == {
        "my_exp_rsi/operators.py": {"corsi.orchestration.sdk"},
        "my_exp_rsi/orchestrator.py": {"corsi.orchestration.sdk"},
    }

    recipe_path = dest / "recipe.yaml"
    plan = build_plan(recipe_path)
    assert plan["kind"] == "workspace"
    assert plan["orchestrator"]["custom"] is True
    assert plan["orchestrator"]["display_name"] == "my_exp_rsi.orchestrator:TargetSeekingOrchestrator"
    assert plan["pythonpath"] == [str(dest.resolve())]
    rendered = format_plan_text(plan)
    assert "my_exp_rsi.orchestrator:TargetSeekingOrchestrator [custom]" in rendered
    assert "pythonpath:" in rendered

    # Evaluator matches local_command contract offline and scores seed solution realistically.
    evaluator = dest / "benchmarks" / "evaluator.py"
    solution = dest / "seed" / "solution.py"
    prep = subprocess.run(
        [sys.executable, str(evaluator), "prepare"],
        check=True,
        capture_output=True,
        text=True,
    )
    tasks = json.loads(prep.stdout)["tasks"]
    splits = {task["split"] for task in tasks}
    assert splits == {"train", "val", "test"}

    scores = []
    for task in tasks:
        if task["split"] != "train":
            continue
        sol = subprocess.run(
            [sys.executable, str(solution)],
            input=json.dumps({"public_input": task["public_input"]}),
            check=True,
            capture_output=True,
            text=True,
        )
        grade_req = {
            "task_id": task["task_id"],
            "split": task["split"],
            "public_input": task["public_input"],
            "reference": task["reference"],
            "result": {"status": "completed", "output": sol.stdout.strip()},
        }
        graded = subprocess.run(
            [sys.executable, str(evaluator), "grade"],
            input=json.dumps(grade_req),
            check=True,
            capture_output=True,
            text=True,
        )
        payload = json.loads(graded.stdout)
        scores.append(payload["scores"]["score"])
    assert 0.0 < sum(scores) / len(scores) < 1.0


def test_bottleneck_diagnoser_skips_pass_public_feedback(tmp_path: Path):
    dest = tmp_path / "diag-exp"
    init_project(dest, template="custom")

    with WorkspaceImportScope([dest]):
        ops_mod = importlib.import_module("diag_exp_rsi.operators")
        diagnoser = ops_mod.BottleneckDiagnoser(max_failures=4)
        rollout = {
            "items": [
                {"task_id": "t-pass", "status": "graded", "scores": {"score": 1.0}, "public_feedback": "PASS: 2 + 3 == 5"},
                {
                    "task_id": "t-fail",
                    "status": "graded",
                    "scores": {"score": 0.0},
                    "public_feedback": "FAIL: 2 + 3 * 4 expected 14, got 20",
                },
                {"task_id": "t-err", "status": "error", "public_feedback": None},
            ]
        }
        req = SimpleNamespace(rollout=rollout, focus_paths=("solution.py",))
        ctx = SimpleNamespace(state=None)
        edit_task = diagnoser.run(req, ctx)
        feedback_text = "\n".join(edit_task.feedback)
        assert "t-pass" not in feedback_text
        assert "PASS:" not in feedback_text
        assert "t-fail" in feedback_text
        assert "t-err" in feedback_text


def test_agent_external_orchestrator_with_normal_endings_and_pythonpath(tmp_path: Path, monkeypatch):
    ws = tmp_path / "agent-ext-orch"
    ws.mkdir()
    (ws / "agent_ext_orch.py").write_text(
        """
class AgentExtOrch:
    configurable_operators = ("select", "rollout", "diagnose", "optimize", "filter", "gate")
    normal_endings = ("target_reached",)

    def run(self, ctx):
        return ctx.runtime.finish("target_reached", [ctx.root])
""",
        encoding="utf-8",
    )

    base = yaml.safe_load((PROJECT / "examples/mbpp/liteagent.yaml").read_text(encoding="utf-8"))
    base["pythonpath"] = ["."]
    base["orchestrator"] = {
        "module": "agent_ext_orch",
        "name": "AgentExtOrch",
        "operators": base["orchestrator"]["operators"],
    }
    recipe_path = ws / "recipe.yaml"
    recipe_path.write_text(yaml.safe_dump(base, sort_keys=False), encoding="utf-8")

    # Avoid reading external dataset files while still exercising full plan/compile/load pipeline.
    monkeypatch.setattr(
        "corsi.application.experiment.dataset_provider",
        lambda _benchmark: SimpleNamespace(
            plan_dataset=lambda _cfg, _ctx: {"data": {"kind": "embedded", "files": {}}}
        ),
    )

    resolved = load_experiment(recipe_path)
    assert resolved["config"]["pythonpath"] == [str(ws.resolve())]
    assert "normal_endings" not in resolved["config"]["orchestrator"]

    # compile_policy must accept normalized external orchestrator without normal_endings.
    with WorkspaceImportScope([ws]):
        policy_scope, compiled_ops = compile_policy(
            resolved["config"],
            [],
            resolved["config"]["target"].get("components"),
            backend=resolved["config"]["target"]["backend"],
        )
    assert isinstance(policy_scope, dict)
    assert "select" in compiled_ops

    plan = build_plan(recipe_path)
    assert plan["kind"] == "agent"
    assert plan["orchestrator"]["custom"] is True
    assert plan["orchestrator"]["normal_endings"] == ["target_reached"]
    assert plan["pythonpath"] == [str(ws.resolve())]

    planned = plan_experiment(recipe_path, tmp_path / "planned-out")
    assert isinstance(planned, dict)
    assert "normal_endings" not in planned["resolved"]["config"]["orchestrator"]
    assert planned["recipe"]["pythonpath"] == [str(ws.resolve())]


def test_meta_agent_controller_and_observation_handle_external_orchestrator_without_use(tmp_path: Path):
    run_dir = tmp_path / "ext-run"
    run_dir.mkdir()
    ws_dir = tmp_path / "meta-ws"
    ext_identity = {
        "run_id": "run-ext-1",
        "config": {
            "orchestrator": {
                "module": "ext.orch",
                "name": "ExtOrch",
                "operators": {"optimize": {"module": "ext.ops", "name": "ExtOpt", "config": {}}},
            }
        },
    }

    with patch("corsi.application.meta_agent.controller.hotfix.locate", return_value=(run_dir, ext_identity)):
        # PROMPT_PARAMETER must raise ValueError (not KeyError: 'use') for external orchestrators.
        with pytest.raises(ValueError, match="default serial orchestrator"):
            meta_controller.Monitor(
                run_dir,
                ws_dir,
                {
                    "allow": {PROMPT_PARAMETER: {"group": "prompt", "type": "prompt", "max_chars": 200}},
                    "metric": "score",
                    "direction": "maximize",
                },
            )
        # Without PROMPT_PARAMETER, constructing Monitor succeeds without KeyError.
        monitor = meta_controller.Monitor(
            run_dir,
            ws_dir / "ok",
            {
                "allow": {"loop.stage_timeout": {"group": "timeouts", "min": 10, "max": 600, "max_relative": 0.2}},
                "metric": "score",
                "direction": "maximize",
            },
        )
        assert monitor.directory.is_dir()

    # observation.project_scores and observation.prompt_evidence must not KeyError on missing 'use'.
    view = {
        "evaluations": [{"evaluation_id": "baseline", "snapshot_id": "snap-0", "metrics": {"score": 0.5}}],
        "round_progress": {"rounds": []},
    }
    effective = ext_identity["config"]
    with patch("corsi.application.meta_agent.observation.candidates", return_value={}) as mock_candidates:
        scores = meta_observation.project_scores(view, object(), effective, "score", [])
        assert scores == [{"round": 0, "score": 0.5}]
        assert mock_candidates.call_args.args[1] == "ext.orch:ExtOrch"
        assert mock_candidates.call_args.kwargs.get("allow_fallback") is True
        evidence = meta_observation.prompt_evidence(run_dir, object(), object(), [], view, effective)
        assert evidence == {}


def test_verify_experiment_pair_falls_back_to_report_recipe_for_normal_endings(tmp_path: Path):
    exp_dir = tmp_path / "ext-exp"
    (exp_dir / "run").mkdir(parents=True)
    fake_report = {
        "complete_read": True,
        "selected_version": "snap-1",
        "reason": "target_reached",
        "recipe": {
            "orchestrator": "ext.orch:TargetOrch",
            "orchestrator_normal_endings": ["target_reached"],
        },
        "evaluations": [
            {
                "split": "test",
                "complete": True,
                "snapshot_id": "snap-1",
                "metrics": {"score": 1.0},
            }
        ],
    }
    with patch.object(verify_experiment_pair, "read_report", return_value=fake_report):
        report = verify_experiment_pair.final_report(exp_dir, required=True)
    assert report is fake_report


def test_cli_init_template_and_pythonpath_flags():
    parser = _parser()

    init_args = parser.parse_args(["init", "./demo", "--template", "custom"])
    assert init_args.template == "custom"

    run_args = parser.parse_args(
        ["run", "--resume", "--output", "out", "--pythonpath", "./a", "--pythonpath", "./b"]
    )
    _validate_args(parser, run_args)
    assert run_args.pythonpath == ["./a", "./b"]

    eval_resume_args = parser.parse_args(["evaluate", "--resume", "--output", "out", "--pythonpath", "./ext"])
    _validate_args(parser, eval_resume_args)
    assert eval_resume_args.pythonpath == ["./ext"]

    eval_snapshot_args = parser.parse_args(
        [
            "evaluate",
            "--output",
            "out",
            "--snapshot",
            "s1",
            "--split",
            "val",
            "--evaluation-id",
            "e1",
            "--pythonpath",
            "./ext",
        ]
    )
    _validate_args(parser, eval_snapshot_args)
    assert eval_snapshot_args.pythonpath == ["./ext"]

    hotfix_args = parser.parse_args(["hotfix", "--output", "out", "--patch", "p.yaml", "--pythonpath", "./ext"])
    assert hotfix_args.pythonpath == ["./ext"]

    ckpt_list_args = parser.parse_args(["checkpoint", "list", "--source", "src", "--pythonpath", "./ext"])
    assert ckpt_list_args.pythonpath == ["./ext"]

    ckpt_preview_args = parser.parse_args(
        [
            "checkpoint",
            "preview",
            "--source",
            "src",
            "--source-run-id",
            "r1",
            "--node-id",
            "n1",
            "--pythonpath",
            "./ext",
        ]
    )
    assert ckpt_preview_args.pythonpath == ["./ext"]

    ckpt_create_args = parser.parse_args(
        [
            "checkpoint",
            "create",
            "--source",
            "src",
            "--source-run-id",
            "r1",
            "--node-id",
            "n1",
            "--output",
            "out",
            "--pythonpath",
            "./ext",
        ]
    )
    assert ckpt_create_args.pythonpath == ["./ext"]


def test_print_plan_renders_custom_orchestrator_and_pythonpath(capsys):
    plan = {
        "config": {"name": "demo"},
        "roles": {},
        "effective": {
            "orchestrator_use": "my_pkg.orch:CustomOrch",
            "operators": {"gate": {"module": "my_pkg.ops", "name": "MyGate"}},
        },
        "orchestrator": {
            "display_name": "my_pkg.orch:CustomOrch",
            "custom": True,
        },
        "pythonpath": ["/tmp/ext"],
    }
    _print_plan(plan)
    out = capsys.readouterr().out
    assert "Orchestrator: my_pkg.orch:CustomOrch [custom]" in out
    assert "PYTHONPATH: ['/tmp/ext']" in out
    assert "gate: MyGate" in out


def test_container_only_target_handles_external_orchestrator_without_use():
    from corsi.application.harness import container_only_target

    config = {
        "target": {"backend": "liteagent", "runtime": {}},
        "orchestrator": {"module": "ext.orch", "name": "Ext", "operators": {}},
    }
    assert container_only_target(config) is False


def test_command_recipe_uses_orchestrator_config_for_completion(tmp_path: Path):
    class _FakeRun:
        orchestrator_use = "ext.orch:TargetOrch"
        orchestrator_config = {
            "module": "ext.orch",
            "name": "TargetOrch",
            "normal_endings": ["target_reached"],
        }
        directory = tmp_path

        @staticmethod
        def run():
            return {"reason": "target_reached", "selected_version": "snap-1", "complete_read": True}

    args = type(
        "Args",
        (),
        {
            "recipe": None,
            "resume": True,
            "offline": True,
            "command": "run",
            "audit_final": False,
            "pythonpath": ["./ext"],
        },
    )()
    with (
        patch("corsi.kernel.state.run.resume_run", return_value=nullcontext(_FakeRun())) as mock_resume,
        patch("corsi.adapters.target.lifecycle.requires_final_audit", return_value=False),
    ):
        payload, code = _recipe(args, tmp_path, lambda: False)
    assert code == 0
    assert payload["reason"] == "target_reached"
    assert mock_resume.call_args.kwargs.get("pythonpath_override") == ["./ext"]


def test_prompted_patch_mutator_handles_py_code_fence_and_budget_exhausted(tmp_path: Path):
    from corsi.orchestration.sdk import BudgetExhausted

    dest = tmp_path / "fence-exp"
    init_project(dest, template="custom")

    with WorkspaceImportScope([dest]):
        ops_mod = importlib.import_module("fence_exp_rsi.operators")
        orch_mod = importlib.import_module("fence_exp_rsi.orchestrator")

        class _MemWorkspace:
            def __init__(self, initial: bytes) -> None:
                self.data = initial

            def read_bytes(self, _path: str) -> bytes:
                return self.data

            def write_bytes(self, _path: str, payload: bytes) -> None:
                self.data = payload

        ws = _MemWorkspace(b"def solve(x):\n    return 0\n")
        mutator = ops_mod.PromptedPatchMutator()
        llm_reply = "Here is the fix:\n```py\ndef solve(x):\n    return 42\n```\n"
        ctx = SimpleNamespace(llm=SimpleNamespace(ask=lambda _p: llm_reply))
        req = SimpleNamespace(focus_paths=("solution.py",), instruction="fix", feedback=())
        receipt = mutator.edit(ws, req, ctx)
        assert receipt.changed_paths == ("solution.py",)
        written = ws.data.decode("utf-8")
        assert written.startswith("def solve(x):")
        assert not written.startswith("py")

        # BudgetExhausted during baseline evaluate must still call finish_selected cleanly.
        finished: list[tuple] = []

        class _BudgetRuntime:
            max_attempts = 3
            state = SimpleNamespace(scope=SimpleNamespace(editable=("solution.py",)))

            def evaluate(self, *_a, **_kw):
                raise BudgetExhausted("token limit hit")

            def stop_reason(self):
                return "budget_exhausted"

            def finish_selected(self, reason, versions, selected):
                finished.append((reason, list(versions), selected))
                return {"reason": reason, "selected_version": selected}

        orch = orch_mod.TargetSeekingOrchestrator()
        out = orch.run(SimpleNamespace(runtime=_BudgetRuntime(), operators={}, config={}, root="root-0"))
        assert out["reason"] == "token limit hit"
        assert finished == [("token limit hit", ["root-0"], "root-0")]


def test_agent_experiment_prepare_and_train_only_dataset_with_pythonpath(tmp_path: Path, monkeypatch):
    from corsi.application.experiment import prepare_validated_experiment, validate_experiment
    from corsi.application.experiment_run import _validate_run_dataset

    ws = tmp_path / "agent-prep-ext"
    ws.mkdir()
    (ws / "agent_prep_orch.py").write_text(
        """
class TrainOnlyOrch:
    configurable_operators = ("select", "rollout", "diagnose", "optimize", "filter", "gate")
    required_training_splits = frozenset({"train"})
    normal_endings = ("done",)

    def run(self, ctx):
        return ctx.runtime.finish_selected("done", [ctx.root], ctx.root)
""",
        encoding="utf-8",
    )
    base = yaml.safe_load((PROJECT / "examples/mbpp/liteagent.yaml").read_text(encoding="utf-8"))
    base["pythonpath"] = ["."]
    base["orchestrator"] = {
        "module": "agent_prep_orch",
        "name": "TrainOnlyOrch",
        "operators": base["orchestrator"]["operators"],
    }
    recipe_path = ws / "recipe.yaml"
    recipe_path.write_text(yaml.safe_dump(base, sort_keys=False), encoding="utf-8")

    fake_provider = SimpleNamespace(
        plan_dataset=lambda _cfg, _ctx: {"data": {"kind": "embedded", "files": {}}},
        materialize_dataset=lambda *_a, **_kw: None,
    )
    monkeypatch.setattr("corsi.application.experiment.dataset_provider", lambda _benchmark: fake_provider)
    monkeypatch.setattr("corsi.application.harness.dataset_provider", lambda _benchmark: fake_provider)
    monkeypatch.setattr(
        "corsi.application.doctor.environment_checks",
        lambda *_a, **_kw: [],
    )
    monkeypatch.setattr(
        "corsi.adapters.benchmark.lifecycle.benchmark_broker_readiness",
        lambda *_a, **_kw: [],
    )
    monkeypatch.setattr(
        "corsi.application.doctor.input_resource_checks",
        lambda *_a, **_kw: [],
    )

    plan_dir = tmp_path / "prep_stage"
    plan = validate_experiment(recipe_path, plan_dir, operation="prepare")
    assert plan["recipe"]["pythonpath"] == [str(ws.resolve())]

    # prepare_validated_experiment must succeed without "Prepared Recipe differs" or import error.
    out_recipe_path = prepare_validated_experiment(plan, plan_dir)
    saved_recipe = yaml.safe_load(out_recipe_path.read_text(encoding="utf-8"))
    assert saved_recipe["pythonpath"] == [str(ws.resolve())]
    resolved_json = json.loads((plan_dir / "resolved-experiment.json").read_text(encoding="utf-8"))
    assert resolved_json["config"]["orchestrator"]["normal_endings"] == ["done"]

    # _validate_run_dataset must work on a train-only external orchestrator outside any caller scope.
    train_only_cfg = {
        "pythonpath": [str(ws.resolve())],
        "orchestrator": {"module": "agent_prep_orch", "name": "TrainOnlyOrch"},
        "evaluation": {"benchmark": {"config": {"counts": {"train": 2, "val": 0, "test": 1}}}},
    }
    _validate_run_dataset(train_only_cfg, prepare_only=False, evaluate_only=False)


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["plan", "--config", "r.yaml", "--pythonpath", "./ext"], id="plan"),
        pytest.param(["doctor", "--config", "r.yaml", "--pythonpath", "./ext"], id="doctor"),
        pytest.param(["prepare", "--config", "r.yaml", "--output", "out", "--pythonpath", "./ext"], id="prepare"),
        pytest.param(["agent", "plan", "--config", "r.yaml", "--pythonpath", "./ext"], id="agent-plan"),
    ],
)
def test_cli_rejects_pythonpath_flag_on_unsupported_commands(argv):
    parser = _parser()
    with pytest.raises(_ArgumentExit) as exc_info:
        parser.parse_args(argv)
    assert exc_info.value.code == 2
    assert "unrecognized arguments: --pythonpath" in exc_info.value.message


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["run", "--config", "r.yaml", "--output", "out", "--pythonpath", "./ext"], id="run-config"),
        pytest.param(["run", "--recipe", "r.yaml", "--output", "out", "--pythonpath", "./ext"], id="run-recipe"),
        pytest.param(["run", "--output", "out", "--pythonpath", "./ext"], id="run-no-resume"),
        pytest.param(["evaluate", "--config", "r.yaml", "--output", "out", "--pythonpath", "./ext"], id="eval-config"),
    ],
)
def test_cli_rejects_pythonpath_without_resume_or_snapshot(argv):
    parser = _parser()
    parsed = parser.parse_args(argv)
    with pytest.raises(_ArgumentExit) as exc_info:
        _validate_args(parser, parsed)
    assert exc_info.value.code == 2
    assert "--pythonpath" in exc_info.value.message
