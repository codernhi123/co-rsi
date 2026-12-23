# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Apply bounded file patches to editable resources."""

import json

from corsi.contracts.interfaces import OptimizeOperator
from corsi.harness.components import validate_evolution_resources
from corsi.harness.registry import normalize_resource_validator, resource_validator
from corsi.orchestration.operator.optimize.direct_llm_patch import apply_operations, parse_operations
from corsi.orchestration.operator.shared.resource_strategy import _evidence
from corsi.orchestration.worker_capability import ask_resource_worker
from corsi.substrate.configuration import fields, integer, text

FILE_REPLY = """\
Reply with exactly one balanced JSON object, with no characters after its closing brace.
Example shape only: {"operations":[{"op":"write","path":"skills/main/SKILL.md",\
"content":"general rules\\n"}]}
The operations array closes once, then the root object closes once. \
End the response immediately there.
Escape newlines and quotes inside content as JSON strings. \
Check the entire JSON structure before replying.
Return {"operations":[]} if no justified edit exists. Do not reproduce the example as an edit."""


def _visible(candidate):
    return {path: candidate.read_bytes(path).decode("utf-8") for path in candidate.list_paths()}


class BoundedPatchOptimize(OptimizeOperator):
    retry_safe = False
    required_capabilities = ("model",)

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        options = dict(config)
        reference = options.pop("resource_validator", None)
        policy = fields(
            options,
            dict(
                edit_budget=4,
                max_evidence_chars=30000,
                modules={},
                objective="Improve general task solving using Train evidence; never hardcode answers.",
            ),
        )
        validate_evolution_resources(dict(policy, editable=["prompt", "skill"], readonly=[]))
        integer(policy["edit_budget"], "edit_budget", 1)
        integer(policy["max_evidence_chars"], "max_evidence_chars", 1)
        text(policy["objective"], "objective")
        if reference is not None:
            policy["resource_validator"] = normalize_resource_validator(reference)
        return policy

    def __init__(self, **config):
        self.config = self.normalize_config(config, base_dir=None)

    def optimize(self, candidate, diagnosis, ctx):
        from corsi.orchestration.operator.optimize.direct_llm_patch import PROMPT_TEMPLATE

        files = [
            dict(path=path, access=candidate.access(path), content=content)
            for path, content in _visible(candidate).items()
        ]
        data = dict(
            objective=self.config["objective"],
            files=files,
            edit_budget=self.config["edit_budget"],
            train=_evidence(json.loads(diagnosis.summary), self.config["max_evidence_chars"]),
        )
        ctx.record("bounded-input", data)
        reply = ask_resource_worker(
            ctx, PROMPT_TEMPLATE + "\n" + FILE_REPLY + "\n" + json.dumps(data, ensure_ascii=False)
        )["output"]
        ctx.record("bounded-response", dict(output=reply))
        operations = parse_operations(reply)
        if len(operations) > self.config["edit_budget"]:
            raise ValueError("File patch exceeds edit budget")
        # Validate every path before applying, including operations creating new files.
        for operation in operations:
            if candidate.access(operation["path"]) != "editable":
                raise ValueError("File patch targets a non-editable resource")
            if operation["path"] == "agent.yaml":
                if operation["op"] != "write":
                    raise ValueError("agent.yaml must be replaced with a complete resource configuration")
                resource_validator(self.config.get("resource_validator"))(operation["content"])
        apply_operations(candidate, operations)
