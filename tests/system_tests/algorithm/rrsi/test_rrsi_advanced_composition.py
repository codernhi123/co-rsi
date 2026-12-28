# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline mixed recipes preserve RRSI evidence, feedback and round decisions."""

import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.dispatch.worker import decode
from corsi.kernel.recipe import normalize_recipe
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.substrate.metering.llm_meter import UsageRecorder
from tests.unit_tests.algorithm.rrsi.rrsi_recipe import recipe

pytestmark = pytest.mark.replay_e2e


def mixed_recipe(tmp_path, **worker_options):
    value = recipe(tmp_path, require_findings=True, **worker_options)
    value["orchestrator"]["operators"].update(
        select=dict(use="pareto_selector", config=dict(cost_metric="tokens")),
        rollout=dict(
            use="cached_failure_sampler",
            config=dict(sample_size=1, exploration_fraction=0.25, success_threshold=0.9),
        ),
        diagnose=dict(
            use="structured_rca_diagnoser",
            config=dict(components={"prompt": ["prompts/system.md"]}),
        ),
    )
    return value


def payloads(tmp_path):
    return [json.loads(json.loads(line)[1]["content"]) for line in (tmp_path / "worker.jsonl").read_text().splitlines()]


@pytest.mark.usefixtures("local_component_checks")
def test_mixed_rrsi_uses_findings_and_resumes_without_repeating_calls(tmp_path):
    directory = tmp_path / "run"
    resolved = normalize_recipe(mixed_recipe(tmp_path), base_dir=tmp_path)

    def stop_after_diagnosis(label):
        if label == "diagnose:saved":
            raise InterruptedError("structured diagnosis saved")

    with create_run(resolved, run_dir=directory) as run:
        run._kernel.checkpoint = stop_after_diagnosis
        with pytest.raises(InterruptedError, match="structured diagnosis saved"):
            run.run()
        diagnosis = run._kernel.journal.get("attempt-0:diagnose")
        assert diagnosis is not None
        assert run._kernel.journal.get("attempt-0:optimize:start:0") is None

    worker_log = tmp_path / "worker.jsonl"
    target_log = directory / "target-calls.jsonl"
    previous_workers = worker_log.read_text().splitlines()
    previous_targets = target_log.read_bytes()
    assert len(previous_workers) == 1
    assert len(previous_targets.splitlines()) == 2

    def stop_at_receipt(label):
        if label == "optimize:result":
            raise InterruptedError("first proposal returned")

    with resume_run(directory) as run:
        journal = run._kernel.journal
        run._kernel.checkpoint = stop_at_receipt
        with pytest.raises(InterruptedError, match="first proposal returned"):
            run.run()
        assert journal.get("attempt-0:diagnose") == diagnosis
        assert journal.get("attempt-0:optimize") is None
        assert journal.get("rrsi:round-0:decision") is None
        response = OrchestrationRuntime(run._kernel).artifact("attempt-0:diagnose", "diagnosis-response")
        assert response["agent_usage"]["complete"] is True
        workers = [
            fact for fact in UsageRecorder(run._kernel.archive).facts() if fact["context"]["purpose"] == "worker_usage"
        ]
        assert sorted(fact["context"]["stage"] for fact in workers) == ["diagnose", "optimize"]
        runtime = OrchestrationRuntime(run._kernel)
        first_rollout = runtime.evaluation_report("attempt-0:train")
        sibling = "attempt-1"
        runtime.start(sibling)
        from corsi.contracts.models import RolloutPlan

        task_ids = tuple(task[0] for task in first_rollout["conditions"]["tasks"])
        replayed_batch = runtime.rollout(
            f"{sibling}:rollout",
            run.root_id,
            plan=RolloutPlan(task_ids=task_ids, reuse_result_id=first_rollout["evaluation_id"]),
            attempt=sibling,
        )
        replayed = replayed_batch.report
        assert replayed["evaluation_id"] == first_rollout["evaluation_id"]
        assert replayed["items"] == first_rollout["items"]
    current_workers = worker_log.read_text().splitlines()
    assert current_workers[:1] == previous_workers
    assert target_log.read_bytes() == previous_targets
    diagnosis_request, first_proposal = payloads(tmp_path)
    assert diagnosis_request["rollout"]["items"][0]["task_id"] == "train"
    assert first_proposal["evolution"]["round"] == 0
    assert first_proposal["evolution"]["candidate_slot"] == 0
    assert first_proposal["findings"] == [
        dict(
            observation="Train score is below the fixture target",
            hypothesis="Add one general verification step",
            task_ids=["train"],
            paths=["prompts/system.md"],
            components=["prompt"],
            insufficient_evidence="No causal execution trace",
        )
    ]
    assert all(
        "private/answer" not in json.dumps(payload) and '"split": "test"' not in json.dumps(payload)
        for payload in (diagnosis_request, first_proposal)
    )
    assert sum(fact["usage"]["known_tokens"] for fact in workers) == 10


@pytest.mark.usefixtures("direct_evaluation")
def test_advanced_gate_and_kernel_rrsi_rules_both_apply(tmp_path):
    value = mixed_recipe(tmp_path)
    value["orchestrator"]["operators"]["gate"] = dict(
        use="retention_cost_gate",
        config=dict(cost_metric="tokens", success_threshold=0.75, min_retention=1, min_gain=0, max_cost=1000),
    )
    value["orchestrator"]["config"].update(beta0=0, beta1=0)
    with create_run(normalize_recipe(value, base_dir=tmp_path), run_dir=tmp_path / "run") as run:
        result = run.run()
        assert result["search"]["trajectory"] == [0.5, 0.8, 0.8]
        first = run._kernel.archive.get("attempt-0:terminal")["event"]
        assert first["status"] == "rejected_gate"
        assert json.loads(first["reason"])["reason"] == "cost_rule"
        # The configured Gate accepts this gain, but the Kernel cost rule rejects it.
        saved_gate = run._kernel.journal.get("attempt-0:gate")
        assert decode(saved_gate["value"]).accepted is True
        for attempt in ("attempt-2", "attempt-3"):  # test-lint: allow-loop (asserts multiple attempts from one run)
            event = run._kernel.archive.get(attempt + ":terminal")["event"]
            assert event["status"] == "rejected_gate"
            assert decode(run._kernel.journal.get(attempt + ":gate")["value"]).accepted is False
        # The cheaper candidate satisfies RRSI but is still blocked by domain min_gain.
        assert "gain=" in run._kernel.archive.get("attempt-2:terminal")["event"]["reason"]
        assert result["usage"]["incomplete_usage"] == 7  # unmetered deterministic grades


@pytest.mark.usefixtures("direct_evaluation")
def test_rrsi_gate_domain_limits_remain_binding_with_advanced_diagnosis(tmp_path):
    value = mixed_recipe(tmp_path)
    value["orchestrator"]["operators"]["gate"]["config"] = dict(max_cost=110, min_retention=1, success_threshold=0.75)

    def stop_at_first_outcome(label):
        if label == "rrsi:candidate:saved":
            raise InterruptedError(label)

    with create_run(normalize_recipe(value, base_dir=tmp_path), run_dir=tmp_path / "run") as run:
        run._kernel.checkpoint = stop_at_first_outcome
        with pytest.raises(InterruptedError, match="rrsi:candidate:saved"):
            run.run()
        entry = run._kernel.journal.get("rrsi:attempt-0:outcome")
        assert entry["result"]["status"] == "rejected_gate"
        assert entry["measurement"]["cost"] == 120
        gate = decode(run._kernel.journal.get("attempt-0:gate")["value"])
        assert not gate.accepted
        assert json.loads(gate.reason)["reason"] == "domain_guard"
        assert json.loads(entry["result"]["reason"])["reason"] == "domain_guard"


@pytest.mark.usefixtures("local_component_checks")
def test_invalid_native_diagnosis_never_reaches_mutation_or_gate(tmp_path):
    value = mixed_recipe(tmp_path, diagnosis_fault="incomplete")
    value["loop"]["max_attempts"] = 1
    with create_run(normalize_recipe(value, base_dir=tmp_path), run_dir=tmp_path / "run") as run:
        result = run.run()
        assert result["selected_version"] == run.root_id
        terminals = run._kernel.archive.query(kind="attempt_finished")
        assert terminals and all(e["event"]["status"] == "failed" for e in terminals)
        assert all(e["event"]["stage"] == "diagnose" for e in terminals)
        assert len(terminals) == 2
        for index in range(2):
            for stage in ("select", "rollout:plan", "diagnose"):
                assert run._kernel.journal.get(f"call:attempt-{index}:{stage}:identity") is not None
            for stage in ("optimize", "filter", "gate"):
                assert run._kernel.journal.get(f"attempt-{index}:{stage}") is None
                assert run._kernel.journal.get(f"call:attempt-{index}:{stage}:identity") is None
            assert not run._kernel.archive.evaluation(f"attempt-{index}:candidate-val")
        worker_facts = [
            fact for fact in UsageRecorder(run._kernel.archive).facts() if fact["context"]["purpose"] == "worker_usage"
        ]
        assert len(worker_facts) == 2
        assert all(
            fact["context"]["stage"] == "diagnose" and fact["usage"]["complete"] is False for fact in worker_facts
        )
    calls = payloads(tmp_path)
    assert len(calls) == 2 and all("rollout" in payload for payload in calls)
    assert result["reason"] == "attempt_limit"
    assert result["usage"]["incomplete_usage"] >= len(worker_facts)
