# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Actual native liteagent client, with every model response served on localhost."""

import json

import pytest

from corsi.kernel.assembly import create_run
from corsi.kernel.recipe import normalize_recipe
from corsi.orchestration.runtime import OrchestrationRuntime
from tests.support.liteagent_http import provider
from tests.unit_tests.algorithm.rrsi.rrsi_recipe import recipe

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("direct_evaluation")
def test_worker_receipt_feeds_structured_diagnosis_and_rrsi_proposal(tmp_path, monkeypatch):
    requests, payloads = [], []
    finding = dict(
        observation="Train score is below the fixture target",
        hypothesis="Add a reusable verification step",
        task_ids=["train"],
        paths=["prompts/system.md"],
        components=["prompt"],
        insufficient_evidence="No causal execution trace",
    )

    def transform(response):
        payload = None
        for message in requests[-1]["messages"]:
            for line in str(message.get("content", "")).splitlines():
                try:
                    candidate = json.loads(line)
                except ValueError:
                    continue
                if isinstance(candidate, dict) and any(k in candidate for k in ("rollout", "evolution", "edits")):
                    payload = candidate
        assert payload is not None, requests[-1]["messages"]
        payloads.append(payload)
        if "rollout" in payload:
            answer = dict(summary="Inspect the observed Train failure", findings=[finding])
        elif "evolution" in payload:
            # No proposal can be generated unless the full diagnostic evidence arrived.
            assert payload["findings"] == [finding]
            slot = payload["evolution"]["candidate_slot"]
            old = next(f["content"] for f in payload["files"] if f["path"] == "prompts/system.md")
            answer = dict(
                edits=[
                    dict(
                        component="prompt",
                        hypothesis=finding["hypothesis"],
                        operation=dict(
                            op="replace",
                            path="prompts/system.md",
                            old_text=old,
                            new_text=f"S={0.7 + 0.1 * slot:.1f};C=100;native-slot={slot}",
                        ),
                    )
                ]
            )
        else:
            answer = dict(accept=True, reason="one reusable fixture mechanism", components=["prompt"])
        response["choices"][0]["message"]["content"] = json.dumps(answer)

    with provider(transform=transform) as (llm, recorded):
        requests = recorded
        for name, key in (
            ("CORSI_TEST_API_KEY", "api_key"),
            ("CORSI_TEST_BASE_URL", "base_url"),
            ("CORSI_TEST_MODEL", "model_name"),
        ):
            monkeypatch.setenv(name, llm[key])
        value = recipe(tmp_path, attempts=1)
        (tmp_path / "seed/components.yaml").write_text("prompt:\n- prompts/**\n", encoding="utf-8")
        value["worker"]["client"] = dict(
            module="corsi.adapters.worker.client",
            name="AgentClient",
            config=dict(
                backend="liteagent",
                api_key_env="CORSI_TEST_API_KEY",
                base_url_env="CORSI_TEST_BASE_URL",
                model_env="CORSI_TEST_MODEL",
                model_api="chat_completions",
                max_turns=1,
                max_tokens=2048,
                timeout=30,
            ),
        )
        value["orchestrator"]["operators"]["diagnose"] = dict(
            use="structured_rca_diagnoser",
            config=dict(components={"prompt": ["prompts/system.md"]}),
        )
        value["orchestrator"]["operators"]["rollout"] = dict(
            use="cached_failure_sampler",
            config=dict(sample_size=1, exploration_fraction=0.25, success_threshold=0.9),
        )
        value["loop"].update(stage_timeout=60, total_timeout=240)
        directory = tmp_path / "run"

        def stop_when_filter_is_committed(label):
            if label == "filter:committed":
                raise InterruptedError(label)

        with create_run(normalize_recipe(value, base_dir=tmp_path), run_dir=directory) as run:
            run._kernel.checkpoint = stop_when_filter_is_committed
            with pytest.raises(InterruptedError, match="filter:committed"):
                run.run()
            assert (
                OrchestrationRuntime(run._kernel).artifact("attempt-0:diagnose", "diagnosis-response")["agent_usage"][
                    "complete"
                ]
                is True
            )
            assert run._kernel.journal.get("call:attempt-0:gate:identity") is None
        assert len(requests) == 3
        diagnosis, proposal, critic = payloads
        assert "rollout" in diagnosis and proposal["findings"] == [finding]
        assert "evolution" in proposal and len(critic["edits"]) == 1
        assert all("private/answer" not in json.dumps(p) for p in payloads)
        from corsi.report.evolution_details import details
        from corsi.report.reading import GROUPS
        from corsi.report.reporting import read_report

        report = read_report(directory)
        groups = details(directory, report)["cost_groups"]
        assert groups["worker_filter"]["known_calls"] == 1
        assert groups["worker_diagnose"]["known_calls"] == 1
        assert groups["worker_optimize"]["known_calls"] == 1
        assert groups["unclassified"]["known_calls"] == 0
        for field in ("known_calls", "known_tokens"):  # test-lint: allow-loop (asserts usage totals on one report)
            assert sum(group[field] for group in groups.values()) == report["usage"][field]
        assert GROUPS["worker_filter"] == "候选审查"
