# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Propose bounded memory and retrieval changes."""

import json

from corsi.algorithm.memevolve.policy import MEMORY, POLICY, valid_memory, valid_policy
from corsi.contracts.interfaces import OptimizeOperator
from corsi.orchestration.operator.shared.structured_prompt import invoke
from corsi.substrate.configuration import fields


class MemoryProposal(OptimizeOperator):
    required_capabilities = ("model",)
    train_only_context = True

    @staticmethod
    def normalize_config(config, *, base_dir):
        return fields(config, {})

    # The managed Operator signature requires an instance method.
    def optimize(self, candidate, diagnosis, ctx):  # noqa: PLR6301
        memory = json.loads(candidate.read_bytes(MEMORY))
        policy = json.loads(candidate.read_bytes(POLICY))
        updated = invoke(ctx, "memory-content", (
            "Distill reusable reasoning guidance from public Train evidence. Return a JSON list of at most 32 "
            "nonempty strings (512 characters each). Preserve useful prior guidance. Do not store task answers."
        ), dict(entries=memory, train=ctx.inputs.get("train")))
        entries = _parse(updated)
        if not valid_memory(entries):
            ctx.record("proposal", dict(reason="invalid_memory"))
            return
        proposed = invoke(ctx, "memory-architecture", (
            "Identify retrieval bottlenecks and choose a different retrieval policy for this memory. Return only "
            'a JSON object with ranking ("overlap", "phrase", or "recent") and integer limit (1 through 8).'
        ), dict(entries=entries, policy=policy, train=ctx.inputs.get("train"), slot=ctx.inputs.get("slot")))
        revised = _parse(proposed)
        if not valid_policy(revised) or revised == policy:
            ctx.record("proposal", dict(reason="invalid_or_unchanged_policy"))
            return
        for path, value in ((MEMORY, entries), (POLICY, revised)):
            candidate.write_bytes(path, (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode())
        ctx.record("proposal", dict(reason="applied"))


def _parse(text):
    try:
        return json.loads(text)
    except ValueError:
        return None
