# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Update optimization memory after a paired Train decision."""

import json

from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport
from corsi.orchestration.operator.shared.structured_prompt import invoke
from corsi.substrate.configuration import fields


def _parse_rows(reply):
    text = reply.strip()
    opening, _, rest = text.partition("\n")
    body, _, closing = rest.rpartition("\n")
    if opening.strip().lower() in ("```", "```json") and closing.strip() == "```":
        text = body
    rows = json.loads(text)
    if not isinstance(rows, list):
        raise ValueError("Expected a JSON array of issue updates")
    return rows


class IssueTracker(DiagnoseOperator):
    required_capabilities = ("model",)
    train_only_context = True

    @staticmethod
    def normalize_config(config, *, base_dir):
        return fields(config, {})

    # The managed Operator signature requires an instance method.
    def diagnose(self, parent, rollout, ctx):  # noqa: PLR6301
        data = dict(ctx.inputs)
        reply = invoke(ctx, "skilladam-memory", (
            "Maintain agent skill issue memory from the supplied Train trajectories, proposal, and gate outcome. "
            "Return only a JSON list of objects with label, description, evidence, status (open or resolved), "
            "and approach. Reuse stable labels, reopen recurrent problems, and record attempted solutions."
        ), data)
        try:
            rows = _parse_rows(reply)
        except ValueError as error:
            ctx.record("skilladam-memory-parse-error", {"reason": str(error)})
            rows = []
        memory = dict(ctx.inputs.get("memory"))
        for row in rows:
            if not isinstance(row, dict):
                continue
            label = row.get("label")
            if not isinstance(label, str) or not label.strip():
                continue
            issue = dict(memory.get(label, {}))
            for key in ("description", "evidence", "status"):
                value = row.get(key)
                if isinstance(value, str) and (key != "status" or value in ("open", "resolved")):
                    issue[key] = value
            approach = row.get("approach")
            if isinstance(approach, str) and approach.strip():
                issue["attempts"] = [*issue.get("attempts", []), dict(
                    step=ctx.inputs.get("step"), approach=approach, accepted=ctx.inputs.get("accepted"),
                )]
            memory[label] = issue
        return DiagnosisReport(parent.snapshot_id, json.dumps(memory, ensure_ascii=False))
