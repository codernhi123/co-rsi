# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ACE-inspired diagnosis stage, not a full search algorithm."""

from corsi.orchestration.operator.diagnose._method import MethodDiagnoser


class ACEReflectionDiagnoser(MethodDiagnoser):
    object_kind = "playbook"

    method_instructions = """[ACE: diagnose]
Analyze the declared JSON playbook and public task evidence. Identify which existing entry IDs
were helpful, misleading or missing relevant guidance; mention IDs in finding text, not new JSON
fields. Derive actionable reusable lessons grounded in observations. Focus on missing knowledge
that can be added without altering existing entries. Do not invent helpfulness counters."""
