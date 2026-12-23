# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public CLI output generation using real Runner/native processes and HTTP stub."""

import io
import json
import uuid
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest
import yaml

from corsi.application import experiment_run as workflow
from corsi.application.experiment import load_experiment
from corsi.cli import main
from tests.support.liteagent_http import provider
from tests.unit_tests.harness.smoke_recipe import prepare
from tests.unit_tests.run.experiment_cli import cli

pytestmark = [pytest.mark.usefixtures("local_component_checks"), pytest.mark.replay_e2e]


def _build_synthetic_config(tmp_path, monkeypatch, *, evaluation_only: bool):
    from tests.support.paths import PROJECT

    model_env = tmp_path / "model.env"
    model_env.touch()
    monkeypatch.setenv("CORSI_MODEL_ENV_FILE", str(model_env))
    config = tmp_path / "experiment.yaml"
    template = load_experiment(PROJECT / "examples/searchqa/recipe.yaml")["config"]
    if evaluation_only:
        template.update(
            name="readable-native-test",
            orchestrator=dict(use="evaluation", config={}, operators={}),
        )
        template["loop"]["max_attempts"] = 0
    else:
        template["name"] = "readable-native-test"
        template["loop"]["max_attempts"] = 1
        template["worker"]["model_env"] = "MODEL_NAME"
    config.write_text(yaml.safe_dump(template))

    # Replace only data preparation with the repository's existing synthetic
    # scene. Parsing, public orchestration, supervision, native HTTP calls,
    # grading, Archive, final audit and recovery remain real.
    def synthetic(plan, destination, **kwargs):
        frozen = plan["resolved"]["config"]
        path = prepare(destination)
        recipe = yaml.safe_load(path.read_text())
        recipe["loop"].update(frozen["loop"])
        test = path.parent / "tasks/test.jsonl"
        test.write_text(
            json.dumps(
                dict(
                    task_id="test-example",
                    group="test-family",
                    prompt="Reply 42.",
                    expected="42",
                    grading="exact",
                )
            )
            + "\n"
        )
        recipe["evaluation"]["benchmark"]["config"]["test"] = "tasks/test.jsonl"
        path.write_text(yaml.safe_dump(recipe))
        return path

    monkeypatch.setattr(workflow, "prepare_validated_experiment", synthetic)
    # The synthetic preparation has no downloaded sources. Keep its resource
    # plan truthful while retaining real configuration/component/environment checks.
    from corsi.application import experiment

    original_plan = experiment.plan_experiment

    def synthetic_plan(*args, **kwargs):
        plan = original_plan(*args, **kwargs)
        fixture_path = synthetic(plan, tmp_path / ("fixture-" + uuid.uuid4().hex))
        plan["recipe"] = yaml.safe_load(fixture_path.read_text())
        plan["data_plan"] = dict(benchmark="synthetic", cache_key="synthetic", files={})
        resources = [dict(field=split, path=f"tasks/{split}.jsonl", kind="file") for split in ("train", "val", "test")]
        plan["profile"]["dataset_plan"] = dict(
            data=plan["data_plan"],
            generated_resources=resources,
        )
        plan["generated_resources"] = [plan["generated_resources"][0]] + [
            dict(
                item,
                field="evaluation.benchmark.config." + item["field"],
                path=str(Path(plan["base_dir"]) / item["path"]),
            )
            for item in resources
        ]
        return plan

    monkeypatch.setattr(experiment, "plan_experiment", synthetic_plan)
    return config


@pytest.fixture
def synthetic_config(tmp_path, monkeypatch):
    return _build_synthetic_config(tmp_path, monkeypatch, evaluation_only=True)


@pytest.fixture
def synthetic_evolution_config(tmp_path, monkeypatch):
    return _build_synthetic_config(tmp_path, monkeypatch, evaluation_only=False)


def tree(directory):
    return {p.relative_to(directory).as_posix(): p.read_bytes() for p in directory.rglob("*") if p.is_file()}


def test_generated_experiment_public_cli_run_audit_refresh_and_resume(
    tmp_path, synthetic_evolution_config, monkeypatch
):
    from corsi.application import broker_environment
    from corsi.kernel import recipe
    from corsi.kernel.dispatch import preflight

    original_check = preflight.scope_self_check
    checks = []

    def counted_check(**kwargs):
        checks.append(True)
        return original_check(**kwargs)

    monkeypatch.setattr(preflight, "scope_self_check", counted_check)
    root = tmp_path / "new-experiment"
    unaudited_done = False

    def visible_before_request(response):
        summary = (root / "README.md").read_text()
        if not unaudited_done:
            assert "运行中" in summary
        else:
            assert "暂无完整最终成绩" in summary
        assert json.loads((root / "logs/last-command.json").read_text())["outcome"] == "started"

    with provider(transform=visible_before_request) as (llm, requests):
        for key, value in (
            ("OPENAI_API_KEY", llm["api_key"]),
            ("OPENAI_BASE_URL", llm["base_url"]),
            ("MODEL_NAME", llm["model_name"]),
        ):
            monkeypatch.setenv(key, value)
        prepared = cli("prepare", "--config", synthetic_evolution_config, "--output", root, "--offline")
        assert len(checks) == 1
        assert prepared["model_calls"] == 0 and not requests
        assert (root / "README.md").is_file() and (root / "input/recipe.yaml").is_file()
        assert not (root / "run").exists() and not (root / "_debug").exists()
        validation = root / "input/tasks/val.jsonl"
        saved_validation = validation.read_bytes()
        validation.unlink()
        before = tree(root)
        from tests.unit_tests.cli.commands import command

        rejected = command("run", "--output", root, "--resume", "--format", "json")
        assert rejected.returncode == 1
        assert "No such file or directory" in rejected.stderr and str(validation) in rejected.stderr
        assert tree(root) == before
        assert not (root / "run").exists() and not requests
        validation.write_bytes(saved_validation)
        assert len(checks) == 1  # Missing frozen input is rejected before the scope self-check.
        unaudited = cli("run", "--output", root, "--resume")
        unaudited_done = True
        unaudited_requests = len(requests)
        assert len(checks) == 2
        assert unaudited["reason"] == "attempt_limit" and not unaudited["final_complete"]
        assert unaudited["metrics"] is None and unaudited_requests == 6
        assert "暂无完整最终成绩" in (root / "README.md").read_text()
        load_recipe = recipe.load_recipe

        def load_changed_implementation(path, **kwargs):
            resolved = load_recipe(path, **kwargs)
            implementations = resolved.implementations
            target = implementations["target.adapter"]
            target["retry_safe"] = not target["retry_safe"]
            return recipe.ResolvedRecipe(
                resolved.config,
                implementations,
                base_dir=resolved.base_dir,
                input_resources=resolved.input_resources,
            )

        def unexpected_connection(*args, **kwargs):
            pytest.fail("Broker preparation must follow frozen identity validation")

        with monkeypatch.context() as changed:
            changed.setattr(recipe, "load_recipe", load_changed_implementation)
            changed.setattr(broker_environment, "connection", unexpected_connection)
            rejected = cli("run", "--resume", "--output", root, "--offline", code=2)
            assert len(requests) == unaudited_requests
            assert any("Run identity changed" in check["reason"] for check in rejected["checks"])

        result = cli("run", "--output", root, "--resume", "--audit-final")
        assert result["final_complete"] and result["metrics"]["correct"] == 1
        assert len(requests) == unaudited_requests + 1
        # Deterministic graders declare none; only their five boundaries (2 val, 2 train, test)
        # are unmetered. Native model requests still provide complete token usage.
        assert result["usage"]["incomplete_usage"] == result["usage"]["unmetered"] == 5
        assert result["usage"]["known_calls"] == len(requests) and result["usage"]["known_tokens"] > 0
        assert set(p.name for p in root.iterdir() if not p.name.startswith(".")) == {
            "README.md",
            "changes.md",
            "input",
            "run",
            "reports",
            "logs",
        }
        for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "MODEL_NAME"):
            monkeypatch.delenv(key)
        before = tree(root / "run")
        refreshed = cli("report", "--refresh", "--output", root)
        assert refreshed["model_calls"] == 0 and refreshed["metrics"] == result["metrics"]
        assert tree(root / "run") == before and len(requests) == unaudited_requests + 1
        # Startup now requires fresh environment checks; report-only use above
        # remains possible without credentials and does not optimize run facts.
        cli("run", "--output", root, "--resume", "--audit-final", code=1)
        assert tree(root / "run") == before and len(requests) == unaudited_requests + 1
        for key, value in (
            ("OPENAI_API_KEY", llm["api_key"]),
            ("OPENAI_BASE_URL", llm["base_url"]),
            ("MODEL_NAME", llm["model_name"]),
        ):
            monkeypatch.setenv(key, value)
        restored = cli("run", "--output", root, "--resume", "--audit-final")
        assert restored["metrics"] == result["metrics"] and len(requests) == unaudited_requests + 1
        cli("run", "--output", root, "--resume", "--config", synthetic_evolution_config, code=2)
        assert len(requests) == unaudited_requests + 1
        for folder in (root / "reports", root / "logs"):
            for path in folder.iterdir():
                if path.is_file():
                    assert "local-test-key" not in path.read_text()


def test_independent_evaluate_only_calls_test(tmp_path, synthetic_config, monkeypatch):
    root = tmp_path / "evaluate-only"
    original = workflow.summarize
    observed = []
    fail_publication = True

    def summarize(directory):
        result = original(directory)
        if result["final_complete"]:
            command = json.loads((root / "logs/last-command.json").read_text())
            if command["outcome"] == "failed":
                return result
            assert command["outcome"] == "started"
            observed.append(command["outcome"])
            if fail_publication:
                raise OSError("simulated final publication failure")
            report = json.loads((root / "reports/report.json").read_text())
            groups = json.loads((root / "reports/evolution.json").read_text())["cost_groups"]
            for key in ("known_tokens", "known_calls"):
                assert sum(group[key] for group in groups.values()) == report["usage"][key]
        return result

    monkeypatch.setattr(workflow, "summarize", summarize)
    with provider() as (llm, requests):
        for key, value in (
            ("OPENAI_API_KEY", llm["api_key"]),
            ("OPENAI_BASE_URL", llm["base_url"]),
            ("MODEL_NAME", llm["model_name"]),
        ):
            monkeypatch.setenv(key, value)
        cli("prepare", "--config", synthetic_config, "--output", root, "--offline")
        assert not requests
        cli("evaluate", "--resume", "--output", root, "--offline", code=1)
        assert len(requests) == 1 and observed == ["started"]
        assert json.loads((root / "logs/last-command.json").read_text())["outcome"] == "failed"

        fail_publication = False
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["evaluate", "--resume", "--output", str(root), "--offline"])
        assert code == 0 and len(requests) == 1
        assert len(observed) > 1
        monkeypatch.setattr(workflow, "summarize", original)
        command = json.loads((root / "logs/last-command.json").read_text())
        assert command["outcome"] == "completed"
        assert "最终成绩：Correct=100.00%" in out.getvalue()
        assert "正常完成 1/1" in out.getvalue() and "报告：" in out.getvalue()
        assert "directory:" not in out.getvalue() and "summary:" not in out.getvalue()
        assert "[运行] 开始" in err.getvalue() and "[运行] 结束" in err.getvalue()
        report = json.loads((root / "reports/report.json").read_text())
        assert report["reason"] == "evaluation_only"
        assert report["attempts"] == [] and [e["split"] for e in report["evaluations"]] == ["test"]
        for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "MODEL_NAME"):
            monkeypatch.delenv(key)
        before = tree(root)
        cli("evaluate", "--output", root, "--resume", code=1)
        assert tree(root) == before and len(requests) == 1
        for key, value in (
            ("OPENAI_API_KEY", llm["api_key"]),
            ("OPENAI_BASE_URL", llm["base_url"]),
            ("MODEL_NAME", llm["model_name"]),
        ):
            monkeypatch.setenv(key, value)
        restored = cli("run", "--output", root, "--resume")
        assert restored["metrics"] == report["evaluations"][0]["metrics"] and len(requests) == 1
        for folder in (root / "reports", root / "logs"):
            for path in folder.iterdir():
                if path.is_file():
                    assert "local-test-key" not in path.read_text()


def test_runtime_failure_still_generates_readable_entry_and_logs(tmp_path, synthetic_config, monkeypatch):
    root = tmp_path / "failed"
    with provider(failures=100) as (llm, requests):
        for key, value in (
            ("OPENAI_API_KEY", llm["api_key"]),
            ("OPENAI_BASE_URL", llm["base_url"]),
            ("MODEL_NAME", llm["model_name"]),
        ):
            monkeypatch.setenv(key, value)
        cli(
            "run",
            "--config",
            synthetic_config,
            "--output",
            root,
            "--offline",
            "--audit-final",
            code=1,
        )
        assert requests and (root / "README.md").is_file() and (root / "run/archive.jsonl").is_file()
        summary = (root / "README.md").read_text()
        assert "暂无完整最终成绩" in summary and "本次执行失败" in summary
        assert json.loads((root / "logs/last-command.json").read_text())["outcome"] == "failed"
