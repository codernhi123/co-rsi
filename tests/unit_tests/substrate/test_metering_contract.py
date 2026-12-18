# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit observation sources and durable cost-budget degradation."""

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import RecipeError
from corsi.substrate.metering.llm_meter import BudgetExhausted, CallContext, UsageMeter
from tests.support.evaluation import run, setup
from tests.support.recipe import journal, resolve
from tests.support.recipe_components import Target


def test_unmetered_output_is_not_a_bill_and_cannot_bypass_prior_budget():
    meter = UsageMeter("run", lambda fact: None, token_limit=5)
    ctx = CallContext("run", "target_usage", "execute")
    meter.record(
        "blackbox",
        ctx,
        dict(input_tokens=1000, output_tokens=1000),
        provider="x",
        model="y",
        metering="none",
    )
    assert meter.summary()["known_tokens"] == 0
    assert meter.summary()["unmetered"] == 1
    meter.check_budget()
    meter.record("observed", ctx, dict(input_tokens=3, output_tokens=2), provider="x", model="y")
    with pytest.raises(BudgetExhausted):
        meter.check_budget()


def test_deterministic_grading_keeps_raw_metering_facts_without_missing_usage_warning(caplog):
    facts = []
    meter = UsageMeter("run", facts.append)
    grade = CallContext("run", "grading_usage", "grade")
    target = CallContext("run", "target_usage", "execute")
    for call, context, deterministic in (
        ("deterministic-grade", grade, True),
        ("unmetered-grade", grade, False),
        ("unmetered-target", target, True),
    ):
        meter.record(
            call,
            context,
            None,
            provider="fixture",
            model="fixture",
            metering="none",
            deterministic_grading=deterministic,
        )

    warnings = [message for message in caplog.messages if message.startswith("unmetered:")]
    assert len(warnings) == 2
    assert "unmetered-grade" in warnings[0] and "unmetered-target" in warnings[1]
    assert [fact["call_id"] for fact in facts] == ["deterministic-grade", "unmetered-grade", "unmetered-target"]
    assert all(fact["metering"] == "none" and fact["call_count"] is None for fact in facts)
    assert meter.summary()["unmetered"] == 3


@pytest.mark.parametrize("source", ["gateway", "external", "none"])
def test_target_none_usage_retained_without_budget_stop(source):
    evaluator, target, _, _ = setup()
    target.metering = source

    def execute(*args, **kwargs):
        return dict(output="answer", elapsed=0, status="completed", token_usage=None)

    target.execute = execute
    meter = UsageMeter("run", lambda fact: None)
    evaluator.usage_meter = meter
    report = run(evaluator)
    assert report["complete"]
    summary = meter.summary(purpose="target_usage")
    assert summary["known_tokens"] == 0 and summary["incomplete_usage"] == 10
    assert summary["unmetered"] == (10 if source == "none" else 0)


def test_recipe_rejects_invalid_metering(recipe_config, tmp_path):
    for value in (None, "auto", True):
        recipe_config["worker"]["client"]["metering"] = value
        with pytest.raises(RecipeError, match="worker.client.metering"):
            resolve(recipe_config, tmp_path)


@pytest.mark.usefixtures("local_component_checks")
def test_recipe_captures_declared_and_default_sources(recipe_config, tmp_path):
    recipe = resolve(recipe_config, tmp_path)
    assert recipe.config["worker"]["client"]["metering"] == "external"
    assert recipe.config["target"]["adapter"]["metering"] == "none"
    recipe_config["target"]["adapter"]["metering"] = "gateway"
    assert resolve(recipe_config, tmp_path).config["target"]["adapter"]["metering"] == "gateway"


@pytest.mark.usefixtures("local_component_checks")
def test_unpriced_cost_limit_is_durably_disabled(recipe_config, tmp_path):
    prices = tmp_path / "empty.yaml"
    prices.write_text("unit: per_million_tokens\nproviders: {}\n")
    recipe_config["loop"].update(
        max_attempts=0, budget=dict(cost_limit="0", token_limit=100, price_file=str(prices))
    )
    directory = tmp_path / "run"
    with create_run(resolve(recipe_config, tmp_path), run_dir=directory) as prepared:
        result = prepared.run()
        run_id = prepared.run_id
    assert result["reason"] == "attempt_limit"
    assert result["usage"]["configured_cost_limit"] == "0"
    assert result["usage"]["effective_cost_limit"] is None
    assert result["usage"]["cost_limit_ignored"]
    policy = journal(directory, run_id).get("recipe:cost-policy")
    assert policy["cost_limit_ignored_reason"]
    prices.write_text("invalid external file after initial snapshot")
    with resume_run(directory) as prepared:
        assert prepared.run() == result


def test_snapshot_harness_usage_requirement_is_independent(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from corsi.adapters.targets.harness import agent
    from corsi.adapters.targets.harness.legacy import SnapshotHarness
    from corsi.contracts.benchmark import AdapterError, Task
    from corsi.substrate.metering.external_usage import UsageStats
    from corsi.substrate.storage.snapshot_store import (
        FileRules,
        FileState,
        SnapshotStore,
        build_snapshot,
    )

    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "test"))
    snapshot = store.save(build_snapshot({"prompts/system.md": FileState(b"system")}))
    harness = SnapshotHarness(tmp_path, "run", dict(backend="liteagent", failure_policy="stop", max_tokens=16))
    adapter = SimpleNamespace(run_task=lambda *args, **kwargs: ("answer", [], UsageStats(usage_unknown=True), None))
    monkeypatch.setattr(agent, "create_target", lambda *args, **kwargs: adapter)
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://fixture.invalid/v1")
    monkeypatch.setenv("MODEL_NAME", "fixture")
    task = Task("task", "content", "test", {"prompt": "question"})

    for required in (True, False):
        harness.requires_usage = required
        if required:
            with pytest.raises(AdapterError, match="usage incomplete") as failure:
                harness.execute(snapshot.snapshot_id, task, timeout=5)
            assert failure.value.facts["status"] == "failed"
            assert failure.value.facts["token_usage"]["complete"] is False
        else:
            result = harness.execute(snapshot.snapshot_id, task, timeout=5)
            assert result["status"] == "completed"
            assert result["answer"] == "answer"
            assert result["token_usage"]["complete"] is False


@pytest.mark.parametrize("attempts,enabled", [(0, True), (1, False)])
@pytest.mark.usefixtures("local_component_checks")
def test_cost_limit_only_requires_prices_for_active_models(recipe_config, tmp_path, attempts, enabled):
    prices = tmp_path / "prices.yaml"
    import yaml

    prices.write_text(
        yaml.safe_dump(
            dict(
                unit="per_million_tokens",
                providers=dict(
                    test=dict(
                        models=dict(
                            priced=dict(
                                currency="USD",
                                pricing=dict(
                                    mode="fixed",
                                    rates=dict(input="1", output="2", cache_read="1", cache_write="1"),
                                ),
                            )
                        )
                    )
                ),
            )
        )
    )
    recipe_config["target"]["adapter"].update(module=__name__, name="PricedTarget")
    recipe_config["loop"].update(max_attempts=attempts, budget=dict(cost_limit="1", price_file=str(prices)))
    directory = tmp_path / "run"
    with create_run(resolve(recipe_config, tmp_path), run_dir=directory) as prepared:
        policy = journal(directory, prepared.run_id).get("recipe:cost-policy")
        assert bool(policy["cost_limit_ignored_reason"]) is not enabled


class PricedTarget(Target):
    metering = "external"
    usage_provider = "test"
    usage_model = "priced"
