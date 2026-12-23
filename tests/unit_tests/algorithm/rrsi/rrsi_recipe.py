# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deterministic test-only Target, grader and metered text Worker. No network."""

import json
import re
from pathlib import Path

from corsi.substrate.configuration import fields
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.recipe_components import Benchmark as PreparedBenchmark


class Target:
    metering = "external"
    execution_timeout = 5
    requires_usage = True
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    def __init__(self):
        self.runtime = None

    @classmethod
    def from_runtime(cls, config, runtime):
        instance = cls()
        instance.runtime = runtime
        return instance

    def execute(self, snapshot_id, task, *, timeout):
        store = SnapshotStore(self.runtime["directory"], FileRules(lambda _: True, "rrsi-test"), create=False)
        source = store.load(snapshot_id).files["prompts/system.md"].content.decode()
        score, cost = re.search(r"S=([.0-9]+);C=([0-9]+)", source).groups()
        cost = int(cost)
        with (Path(self.runtime["directory"]) / "target-calls.jsonl").open("a") as stream:
            stream.write(json.dumps(dict(snapshot=snapshot_id, task=task.task_id, repetition=task.repetition)) + "\n")
        return dict(
            status="completed",
            output=dict(score=float(score), tokens=cost),
            elapsed=0.01,
            token_usage=dict(
                provider="fixture",
                model="fixture",
                complete=True,
                usage=dict(input_tokens=max(0, cost - 1), output_tokens=min(1, cost)),
            ),
        )


class Benchmark(PreparedBenchmark):
    grader_id, runtime_id = "rrsi-fixture-v1", "rrsi-fixture-v1"
    failure_scores = dict(score=0, tokens=0)
    metrics = dict(
        score=dict(unit="fraction", direction="maximize", aggregation="mean"),
        tokens=dict(unit="token", direction="minimize", aggregation="mean", source="observed_execution_tokens"),
    )

    def grade(self, task, output, *, timeout):
        return dict(scores=dict(score=output["payload"]["score"]), artifacts=[])


class Worker:
    metering = "external"
    usage_protocol = "corsi.external-agent.v1"
    retry_safe = False

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config,
            dict(
                log="worker.jsonl",
                fail_critic=False,
                incomplete=False,
                reject_critic=False,
                zero_cost_candidate=False,
                diagnosis_fault=None,
                require_findings=False,
            ),
        )
        result["log"] = str((Path(base_dir) / result["log"]).resolve())
        return result

    def __init__(
        self,
        log,
        fail_critic=False,
        incomplete=False,
        reject_critic=False,
        zero_cost_candidate=False,
        diagnosis_fault=None,
        require_findings=False,
    ):
        self.log, self.fail_critic, self.incomplete = Path(log), fail_critic, incomplete
        self.reject_critic, self.zero_cost_candidate = reject_critic, zero_cost_candidate
        self.diagnosis_fault, self.require_findings = diagnosis_fault, require_findings

    async def invoke(self, *, messages):
        payload = json.loads(messages[1]["content"])
        with self.log.open("a") as stream:
            stream.write(json.dumps(messages) + "\n")
        diagnostic = "rollout" in payload
        if diagnostic:
            finding = dict(
                observation="Train score is below the fixture target",
                hypothesis="Add one general verification step",
                task_ids=[payload["rollout"]["items"][0]["task_id"]],
                paths=["prompts/system.md"],
                components=["prompt"],
                insufficient_evidence="No causal execution trace",
            )
            if self.diagnosis_fault == "task":
                finding["task_ids"] = ["test"]
            elif self.diagnosis_fault == "path":
                finding["paths"] = ["private/answer.json"]
            elif self.diagnosis_fault == "component":
                finding["components"] = ["undeclared"]
            answer = dict(summary="Investigate the observed Train failure", findings=[finding])
        elif "evolution" in payload:
            if self.require_findings:
                if not (
                    payload["findings"]
                    == [
                        dict(
                            observation="Train score is below the fixture target",
                            hypothesis="Add one general verification step",
                            task_ids=["train"],
                            paths=["prompts/system.md"],
                            components=["prompt"],
                            insufficient_evidence="No causal execution trace",
                        )
                    ]
                ):
                    raise AssertionError
            d = payload["evolution"]
            t, slot = d["round"], d["candidate_slot"]
            scores = [[(0.7, 120), (0.8, 100)], [(0.795, 70), (0.79, 110)]]
            if self.zero_cost_candidate:
                scores[0] = [(0.7, 0), (0.6, 100)]
            score, cost = scores[t][slot]
            old = next(f["content"] for f in payload["files"] if f["path"] == "prompts/system.md")
            answer = dict(
                edits=[
                    dict(
                        component="prompt",
                        hypothesis="one fixture procedure",
                        operation=dict(
                            op="replace",
                            path="prompts/system.md",
                            old_text=old,
                            new_text=f"S={score};C={cost};R={t};V={slot}",
                        ),
                    )
                ]
            )
        else:
            if self.fail_critic:
                raise RuntimeError("injected critic provider error")
            answer = (
                dict(
                    accept=False,
                    reason="fixture: task-specific mechanism is unsupported",
                    components=[],
                )
                if self.reject_critic
                else dict(accept=True, reason="single fixture mechanism", components=["prompt"])
            )
        return dict(
            output=json.dumps(answer),
            error="injected diagnostic error" if diagnostic and self.diagnosis_fault == "error" else None,
            agent_usage=dict(
                complete=not self.incomplete and not (diagnostic and self.diagnosis_fault == "incomplete"),
                call_count=1,
                usage=dict(input_tokens=3, output_tokens=2),
            ),
        )


def recipe(tmp_path, *, attempts=2, **worker_options):
    from tests.support.recipe import make_config

    result = make_config(tmp_path)
    (tmp_path / "seed/solver.py").unlink()
    (tmp_path / "seed/prompts").mkdir()
    (tmp_path / "seed/prompts/system.md").write_text("S=0.5;C=100;seed")
    result["scope"] = dict(editable=["prompts/system.md"], readonly=[], no_access=[])
    result["target"]["include"] = ["**"]
    result["target"]["adapter"] = dict(module=__name__, name="Target")
    result["evaluation"]["benchmark"] = dict(module=__name__, name="Benchmark", config=dict(log="prepare.log"))
    result["evaluation"].update(primary_metric="score", repetitions=1)
    result["worker"] = dict(
        client=dict(module=__name__, name="Worker", config=worker_options),
        provider="fixture",
        model_name="fixture",
    )
    result["loop"].update(max_attempts=attempts, max_retries=0, stage_timeout=10, total_timeout=180)
    result["orchestrator"].update(
        use="rrsi",
        config=dict(
            feedback_scope="val_aggregates",
            noise_band=0.02,
            noise_note="test-only fixture",
            w_s=0,
            w_c=1,
        ),
    )
    result["orchestrator"]["operators"] = dict(
        select=dict(use="latest_accepted"),
        rollout=dict(use="full_or_random_sampler"),
        diagnose=dict(use="raw_passthrough"),
        optimize=dict(use="rrsi_patch", config=dict(objective="fixture reliability")),
        filter=dict(use="rrsi_critic"),
        gate=dict(use="rrsi_gate"),
    )
    return result
