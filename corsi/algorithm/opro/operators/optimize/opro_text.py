# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Propose one complete UTF-8 text collection against the frozen base."""

import json

from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import EditReceipt
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.optimize.skill_patch import document
from corsi.orchestration.operator.shared.structured_prompt import invoke
from corsi.substrate.configuration import fields, text

PROMPT = """Propose improved reusable texts for the given objective and Train metric.
The history contains comparable archive scores ordered from worst to best.
Use the public examples to reason about reusable strategies. Do not memorize answers.
Return a JSON object mapping every path in baseline_texts to its complete replacement
text. Keep paths that need no change, with their original contents. Do not add paths."""


class OPROTextOptimizer(OptimizeOperator):
    required_capabilities = ("model",)
    metering = "gateway"
    retry_safe = True
    train_only_context = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, {}, ("objective",))
        text(result["objective"], "objective")
        return result

    def __init__(self, objective):
        self.objective = objective

    def edit(self, workspace, task, ctx):
        """Edit scoped UTF-8 texts from either a structured OPRO JSON plan or an EditTask."""
        raw_instruction = getattr(task, "instruction", None)
        if raw_instruction is None:
            raw_instruction = getattr(task, "summary", "")
        original = None
        try:
            parsed = json.loads(raw_instruction) if isinstance(raw_instruction, str) else None
            if isinstance(parsed, dict) and isinstance(parsed.get("baseline_texts"), dict) and parsed["baseline_texts"]:
                original = parsed["baseline_texts"]
                data = parsed
        except ValueError:
            parsed = None
        if original is None:
            original = {}
            for path in sorted(workspace.list_paths()):
                if workspace.access(path) != "editable":
                    continue
                try:
                    original[path] = workspace.read_bytes(path).decode("utf-8")
                except UnicodeDecodeError:
                    continue
            if not original:
                raise InvalidOperatorOutput("OPRO requires at least one editable UTF-8 text file")
            data = dict(baseline_texts=original, instruction=str(raw_instruction or ""))
            if ctx.state is not None:
                history = []
                for rec in ctx.state.records(tiers=("retained", "scratch")):
                    if rec.train_metrics:
                        history.append(dict(snapshot_id=rec.snapshot_id, metrics=dict(rec.train_metrics)))
                if history:
                    data["history"] = history
        raw = invoke(ctx, "opro-text", PROMPT, dict(data, objective=self.objective))
        try:
            texts = document(raw)
            if texts.keys() != original.keys():
                raise ValueError("Return the complete text collection at its original paths")
            if any(not isinstance(value, str) or "\0" in value for value in texts.values()):
                raise ValueError("Every replacement must be UTF-8 text")
            replacements = {path: value.encode("utf-8") for path, value in texts.items()}
        except (ValueError, TypeError) as exc:
            raise InvalidOperatorOutput(str(exc)) from exc
        changed = []
        for path, content in replacements.items():
            if workspace.read_bytes(path) != content:
                workspace.write_bytes(path, content)
                changed.append(path)
        return EditReceipt(summary=f"Updated {len(changed)} text file(s)", changed_paths=tuple(changed))

    def optimize(self, candidate, diagnosis, ctx):
        try:
            data = json.loads(diagnosis.summary)
            original = data["baseline_texts"]
            if not isinstance(original, dict) or not original:
                raise ValueError("Expected the frozen text collection")
        except (ValueError, TypeError, KeyError) as exc:
            raise InvalidOperatorOutput("OPRO requires a text history diagnosis") from exc
        raw = invoke(ctx, "opro-text", PROMPT, dict(data, objective=self.objective))
        try:
            texts = document(raw)
            if texts.keys() != original.keys():
                raise ValueError("Return the complete text collection at its original paths")
            if any(not isinstance(value, str) or "\0" in value for value in texts.values()):
                raise ValueError("Every replacement must be UTF-8 text")
            replacements = {path: value.encode("utf-8") for path, value in texts.items()}
        except (ValueError, TypeError) as exc:
            raise InvalidOperatorOutput(str(exc)) from exc
        for path, content in replacements.items():
            if candidate.read_bytes(path) != content:
                candidate.write_bytes(path, content)
