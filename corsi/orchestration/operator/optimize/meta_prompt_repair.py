# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Apply one externally proposed prompt edit as a normal managed candidate."""

import hashlib
import re

from corsi.contracts.interfaces import OptimizeOperator
from corsi.substrate.configuration import fields

PATH = "prompts/system.md"


def validate_repair(value, maximum=300):
    if not isinstance(value, dict) or set(value) != {"sha256", "old_text", "new_text"}:
        raise ValueError("Prompt repair requires sha256, old_text and new_text")
    if not isinstance(value["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["sha256"]):
        raise ValueError("Prompt repair needs the observed file digest")
    for key in ("old_text", "new_text"):
        if not isinstance(value[key], str) or not value[key].strip() or len(value[key]) > maximum:
            raise ValueError("Prompt repair must be a nonempty bounded text replacement")
        if "\n" in value[key] or "\r" in value[key]:
            raise ValueError("Prompt repair is limited to a single paragraph")
    if value["old_text"] == value["new_text"]:
        raise ValueError("Prompt repair must change text")
    return dict(value)


class MetaPromptRepair(OptimizeOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, dict(repair=None))
        if result["repair"] is not None:
            result["repair"] = validate_repair(result["repair"])
        return result

    def __init__(self, repair=None):
        self.repair = validate_repair(repair) if repair is not None else None

    def optimize(self, candidate, diagnosis, ctx):
        if self.repair is None:
            return
        raw = candidate.read_bytes(PATH)
        current, repair = raw.decode("utf-8"), self.repair
        if hashlib.sha256(raw).hexdigest() != repair["sha256"]:
            # Reusing a queued repair on its already-repaired descendant is a no-op.
            if repair["old_text"] not in current and current.count(repair["new_text"]) == 1:
                return
            raise ValueError("Prompt changed since diagnosis; refuse stale repair")
        if current.count(repair["old_text"]) != 1:
            raise ValueError("Prompt replacement must match exactly once")
        candidate.write_bytes(PATH, current.replace(repair["old_text"], repair["new_text"], 1).encode())
        ctx.record("meta-prompt-repair", dict(path=PATH, **repair))
