# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared recipe and recording doubles for pairwise Gate tests."""

import json
from pathlib import Path

from corsi.contracts.models import Decision
from corsi.orchestration.operator.gate.retention_cost_gate import RetentionCostGate
from corsi.substrate.configuration import fields
from tests.support.advanced_pipeline import advanced_config

MODULE = __name__


def paired_config(recipe_config, *, outcome="candidate_win", gate="PairedGate"):
    config = advanced_config(recipe_config)
    gate_config = config["orchestrator"]["operators"]["gate"]["config"]
    if gate == "PairedGate":
        config["orchestrator"]["operators"]["gate"] = dict(module=MODULE, name=gate, config=gate_config)
    config["evaluation"]["pairwise"] = dict(module=MODULE, name="Evaluator", config=dict(outcome=outcome))
    return config


def calls(directory):
    path = directory / "pairwise-calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class Evaluator:
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, dict(outcome="candidate_win"))

    @classmethod
    def from_runtime(cls, config, runtime):
        return cls(runtime["directory"], config["outcome"], runtime["benchmark_config"])

    def __init__(self, directory, outcome, benchmark_config):
        self.directory, self.outcome, self.benchmark_config = (
            Path(directory),
            outcome,
            benchmark_config,
        )

    def compare(self, parent, candidate, *, context):
        with (self.directory / "pairwise-calls.jsonl").open("a") as stream:
            stream.write(
                json.dumps(
                    dict(
                        parent=parent,
                        candidate=candidate,
                        context=context,
                        benchmark_config=self.benchmark_config,
                    )
                )
                + "\n"
            )
        return dict(
            outcome=self.outcome,
            token_usage=dict(
                provider="test",
                model="pairwise",
                usage=dict(input_tokens=5, output_tokens=5),
                granularity="aggregate",
                call_count=2,
            ),
        )


class PairedGate(RetentionCostGate):
    """Retention Gate that additionally requires the pairwise outcome ``candidate_win``."""

    def decide_paired(self, candidate_gate, parent_gate, pairwise, ctx):
        if pairwise["outcome"] != "candidate_win":
            return Decision(False, "reject:pairwise=" + pairwise["outcome"])
        decision = self.decide(candidate_gate, parent_gate, ctx)
        return Decision(decision.accepted, decision.reason + ";pairwise=" + pairwise["outcome"])
