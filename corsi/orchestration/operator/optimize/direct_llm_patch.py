# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Backward-compatible default managed file patch strategy."""

from corsi.orchestration.operator.optimize.llm_patch_mutator import (
    PROMPT_TEMPLATE as PROMPT_TEMPLATE,
)
from corsi.orchestration.operator.optimize.llm_patch_mutator import (
    FileOperationError as FileOperationError,
)
from corsi.orchestration.operator.optimize.llm_patch_mutator import (
    LLMPatchMutator,
)
from corsi.orchestration.operator.optimize.llm_patch_mutator import (
    _pairs as _pairs,
)
from corsi.orchestration.operator.optimize.llm_patch_mutator import (
    apply_operations as apply_operations,
)
from corsi.orchestration.operator.optimize.llm_patch_mutator import (
    feedback_input as feedback_input,
)
from corsi.orchestration.operator.optimize.llm_patch_mutator import (
    parse_operations as parse_operations,
)


class DirectLLMPatch(LLMPatchMutator):
    """Generate one ordered batch of UTF-8 file operations."""
