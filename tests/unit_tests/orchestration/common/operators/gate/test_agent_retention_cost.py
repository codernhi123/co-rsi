# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Portable operator checks: capabilities, Train projection, strict Gate."""

import unittest
from types import SimpleNamespace

from corsi.orchestration.operator.gate.agent_gate import AgentGate


class AgentRetentionCostTests(unittest.TestCase):
    def model(self, complete=True):
        calls = []

        async def invoke(**kwargs):
            calls.append(kwargs)
            files = dict(kwargs.get("files", {}))
            if files:
                files["prompts/system.md"] = b"updated"
            return dict(
                output="diagnosis",
                files=files,
                error=None,
                records=[],
                agent_usage=dict(complete=complete, usage=dict(input_tokens=4, output_tokens=2), call_count=1),
            )

        return SimpleNamespace(invoke=invoke), calls

    def test_gate_preserves_strict_gain_retention_and_token_cap(self):
        def report(first, second, tokens):
            return dict(
                split="val",
                complete=True,
                metrics=dict(correct=(first + second) / 2, tokens=tokens),
                items=[
                    dict(task_id=str(index), repetition=0, scores=dict(correct=score))
                    for index, score in enumerate((first, second))
                ],
            )

        gate = AgentGate()
        self.assertFalse(gate.decide(report(1, 1, 10), report(1, 1, 10), None).accepted)
        self.assertTrue(gate.decide(report(1, 1, 20), report(1, 0, 10), None).accepted)
        self.assertFalse(gate.decide(report(1, 1, 21), report(1, 0, 10), None).accepted)
        self.assertFalse(gate.decide(report(0, 1, 10), report(1, 0, 10), None).accepted)

    def test_gate_rejects_skipped_tasks_and_missing_usage(self):
        parent = dict(
            split="val",
            complete=True,
            metrics=dict(correct=0.5, tokens=10),
            items=[dict(task_id="one", repetition=0, status="graded", scores=dict(correct=1))],
        )
        child = dict(
            split="val",
            complete=True,
            metrics=dict(correct=1, tokens=1),
            items=[dict(task_id="one", repetition=0, status="error", scores=dict(correct=0))],
        )
        self.assertFalse(AgentGate().decide(child, parent, None).accepted)
        child["items"][0].update(status="graded", scores=dict(correct=1))
        child["usage_complete"] = False
        self.assertFalse(AgentGate().decide(child, parent, None).accepted)

    def test_gate_uses_resolved_but_keeps_token_limit(self):
        def report(resolved, tokens):
            return dict(
                split="val",
                complete=True,
                metrics=dict(resolved=resolved, tokens=tokens),
                items=[dict(task_id="one", repetition=0, scores=dict(resolved=resolved))],
            )

        gate = AgentGate(quality_metric="resolved")
        self.assertTrue(gate.decide(report(1, 20), report(0, 10), None).accepted)
        self.assertFalse(gate.decide(report(1, 21), report(0, 10), None).accepted)
        self.assertFalse(gate.decide(report(1, 5), report(1, 10), None).accepted)


if __name__ == "__main__":
    unittest.main()
