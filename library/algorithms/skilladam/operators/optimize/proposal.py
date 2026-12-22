# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Request and apply bounded skill updates through the managed workspace."""

from corsi.contracts.interfaces import OptimizeOperator
from corsi.substrate.configuration import fields
from library.algorithms.skilladam.patch import apply
from library.common.operators._shared.structured_prompt import invoke


class SkillProposal(OptimizeOperator):
    required_capabilities = ("model",)
    train_only_context = True

    @staticmethod
    def normalize_config(config, *, base_dir):
        return fields(config, {})

    # The managed Operator signature requires an instance method.
    def optimize(self, candidate, diagnosis, ctx):  # noqa: PLR6301
        path = ctx.inputs.get("path")
        original = candidate.read_bytes(path).decode("utf-8")
        error = ""
        for attempt in range(ctx.inputs.get("patch_attempts")):
            reply = invoke(ctx, f"skilladam-proposal-{attempt}", (
                "Improve the skill using the Train evidence and previous issue attempts. Prefer reusable changes, "
                "never copy case answers. Return only a unified diff for the given path, with at most budget hunks; "
                "return empty text if no change is justified."
            ), dict(ctx.inputs, skill=original, previous_error=error))
            if not reply.strip():
                break
            try:
                revised = apply(original, reply, path, ctx.inputs.get("budget"))
            except ValueError as exc:
                error = str(exc)
                continue
            if "\0" not in revised and revised.strip() and revised != original:
                candidate.write_bytes(path, revised.encode("utf-8"))
                ctx.record("skilladam-patch", dict(patch=reply))
                return
            error = "Patch produced empty, unchanged or invalid skill text"
        ctx.record("skilladam-patch", dict(patch="", reason=error or "No proposal"))
