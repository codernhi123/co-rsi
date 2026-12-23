# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ACE-inspired proposal stage using validated optimization objects."""

from corsi.orchestration.operator.optimize._method import MethodMutator


class ACEPlaybookMutator(MethodMutator):
    object_kind = "playbook"
    method_instructions = """[ACE: optimize]
Curate only NEW, actionable lessons missing from the current playbook. Each declared file is
JSON with exactly {"entries": [{"id": "unique nonempty id", "content": "nonempty guidance"}]}.
Append new entries with fresh IDs. Preserve every existing entry unchanged and in the same order.
Do not remove, update or reorder entries. Return the standard write/replace file operations,
not ACE-specific operations or extra reasoning fields. If no new lesson is warranted, return
an empty operations list. Do not copy task answers into the playbook."""
