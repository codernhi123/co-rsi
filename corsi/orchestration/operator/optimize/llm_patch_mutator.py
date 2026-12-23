# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One model response, ordered UTF-8 file operations, substrate-owned commit."""

import json

from corsi.contracts.interfaces import OptimizeOperator
from corsi.orchestration.operator.optimize.prompt_templates import FILE_PATCH_PROMPT as PROMPT_TEMPLATE
from corsi.orchestration.operator.shared.evidence import bounded_evidence
from corsi.orchestration.operator.shared.file_operations import (
    FileOperationError as FileOperationError,
)
from corsi.orchestration.operator.shared.file_operations import (
    apply_operations,
    parse_operations,
    unique_fields,
)
from corsi.orchestration.worker_capability import invoke_worker

# Preserve the alias imported by direct_llm_patch.
_pairs = unique_fields


def feedback_input(text, limit):
    omissions = []
    try:
        value = json.loads(text)
    except ValueError:
        value = text

    def shorten(value, path=(), evidence=False):
        if isinstance(value, dict):
            return {
                key: shorten(
                    item,
                    (*path, key),
                    evidence or key in ("output", "evidence", "logs", "log", "reason"),
                )
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [shorten(item, (*path, str(index)), evidence) for index, item in enumerate(value)]
        inline_evidence = evidence or not path
        if isinstance(value, str) and inline_evidence and len(value) > limit:
            # A diagnosis may embed JSON as a string. A second plain slice here
            # would undo the diagnostician's structural evidence budget.
            try:
                parsed = json.loads(value)
            except ValueError:
                parsed = None
            if isinstance(parsed, (dict, list)):
                shortened = bounded_evidence(
                    parsed,
                    max(1, limit),
                    marker="[inline content omitted; full diagnostic artifact retained]",
                )
                omissions.append(dict(path=list(path), omitted_characters=len(value) - len(shortened)))
                return shortened
            omissions.append(dict(path=list(path), omitted_characters=len(value) - limit))
            return value[:limit] + "\n[inline content omitted; full diagnostic artifact retained]"
        return value

    return shorten(value), omissions


class LLMPatchMutator(OptimizeOperator):
    """Managed patch execution template with strategy extension points."""

    method_instructions = ""
    implementation_dependencies = (feedback_input, bounded_evidence)
    retry_safe = True
    required_capabilities = ("model",)

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        from corsi.substrate.configuration import fields, integer, text

        result = fields(config, {"evidence_chars": 12000}, ("objective",))
        text(result["objective"], "objective")
        integer(result["evidence_chars"], "evidence_chars", 0)
        return result

    def __init__(self, objective, evidence_chars=12000):
        if not isinstance(objective, str) or not objective.strip():
            raise ValueError("An optimization objective is required")
        if type(evidence_chars) is not int or evidence_chars < 0:
            raise ValueError("evidence_chars must be a nonnegative integer")
        self.objective, self.evidence_chars = objective, evidence_chars

    @staticmethod
    def prepare(candidate, diagnosis, ctx):
        return True

    @staticmethod
    def prompt_paths(candidate):
        return candidate.list_paths()

    @staticmethod
    def extend_input(data, candidate, diagnosis, ctx):
        return data

    def validate_operations(self, candidate, operations):
        pass

    def prompt(self):
        if not self.method_instructions:
            return PROMPT_TEMPLATE
        return PROMPT_TEMPLATE + "\n## Method strategy\n" + self.method_instructions

    def optimize(self, candidate, diagnosis, ctx):
        if not self.prepare(candidate, diagnosis, ctx):
            return
        if ctx.model is None or ctx.record is None:
            raise ValueError("Optimize requires managed model and artifact capabilities")
        files = []
        for path in self.prompt_paths(candidate):
            try:
                content = candidate.read_bytes(path).decode("utf-8")
            except UnicodeDecodeError:
                files.append(dict(path=path, access=candidate.access(path), omitted="not UTF-8"))
            else:
                files.append(dict(path=path, access=candidate.access(path), content=content))
        feedback, omissions = feedback_input(diagnosis.summary, self.evidence_chars)
        data = dict(
            objective=self.objective,
            scope=ctx.config.get("scope"),
            files=files,
            feedback=feedback,
            omissions=omissions,
        )
        data = self.extend_input(data, candidate, diagnosis, ctx)
        messages = [
            dict(role="system", content=self.prompt()),
            dict(role="user", content=json.dumps(data, ensure_ascii=False)),
        ]
        ctx.record("mutation-input", dict(messages=messages, omissions=omissions))
        text, _ = invoke_worker(ctx, "mutation-response", messages=messages, error_artifact="mutation-error")
        try:
            operations = parse_operations(text)
            self.validate_operations(candidate, operations)
            apply_operations(candidate, operations)
        except Exception as exc:
            ctx.record("mutation-error", dict(kind=type(exc).__name__, reason=str(exc)))
            raise
