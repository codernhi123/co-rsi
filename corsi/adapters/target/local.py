# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit re-export of LocalTarget and AgentTarget from corsi.adapters.target.agent."""

from corsi.adapters.target.agent import (
    EXECUTION_CONTEXT as EXECUTION_CONTEXT,
)
from corsi.adapters.target.agent import (
    LEGACY_WORKSPACE as LEGACY_WORKSPACE,
)
from corsi.adapters.target.agent import (
    PATCH_RESULT as PATCH_RESULT,
)
from corsi.adapters.target.agent import (
    WORKSPACE_CONTEXT as WORKSPACE_CONTEXT,
)
from corsi.adapters.target.agent import (
    AgentTarget as AgentTarget,
)
from corsi.adapters.target.agent import (
    Archive as Archive,
)
from corsi.adapters.target.agent import (
    LocalTarget as LocalTarget,
)
from corsi.adapters.target.agent import (
    _TaskArtifacts as _TaskArtifacts,
)
from corsi.adapters.target.agent import (
    classify_failure as classify_failure,
)
from corsi.adapters.target.agent import (
    validate_workspace_harness as validate_workspace_harness,
)
