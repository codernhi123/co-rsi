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

    def run(self, request, ctx):
        parent = request.parent
        focus_paths = tuple(getattr(request, "focus_paths", ()) or ())
        stage_notes = dict(getattr(request, "stage_notes", None) or {})
        return self._track_input(parent, ctx, focus_paths=focus_paths, stage_notes=stage_notes)

    # The managed Operator signature requires an instance method.
    def diagnose(self, parent, rollout, ctx):
        del rollout
        return self._track_input(parent, ctx, focus_paths=(), stage_notes={})

    def _track_input(self, parent, ctx, *, focus_paths, stage_notes):  # noqa: PLR6301
        cfg = dict(getattr(ctx, "config", None) or {})
        path = focus_paths[0] if focus_paths else str(stage_notes.get("path") or cfg.get("path") or "")
        memory_in = dict(stage_notes.get("memory") or {})
        budget = int(cfg.get("budget", stage_notes.get("budget", 1)))
        patch_attempts = int(cfg.get("patch_attempts", stage_notes.get("patch_attempts", 1)))
        train = list(stage_notes.get("train") or ())
        step = int(cfg.get("step", stage_notes.get("step", 0)))
        accepted = bool(cfg.get("accepted", stage_notes.get("accepted", False)))
        gains = dict(stage_notes.get("gains") or {})
        patch = dict(stage_notes.get("patch") or {})
        data = dict(
            path=path,
            memory=memory_in,
            budget=budget,
            patch_attempts=patch_attempts,
            train=train,
            step=step,
            accepted=accepted,
            gains=gains,
            patch=patch,
        )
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
        memory = dict(memory_in)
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
                    step=step, approach=approach, accepted=accepted,
                )]
            memory[label] = issue
        return DiagnosisReport(parent.snapshot_id, json.dumps(memory, ensure_ascii=False))
