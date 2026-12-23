# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LiteAgent validates selected prompt references within Scope."""

import pytest

from corsi.contracts.models import ScopeSpec
from corsi.harness.liteagent.scoped_resources import validate_scoped_resources
from corsi.substrate.storage.scope_guard import ScopeGuard


@pytest.mark.parametrize(
    "scope,before,after,changes,expected",
    [
        (ScopeSpec(("agent.yaml", "prompts/**")), {}, {}, (), "Selected prompt missing or empty"),
        (ScopeSpec(("agent.yaml",), no_access_globs=("prompts/**",)), {}, {}, (), None),
    ],
)
def test_liteagent_checks_selected_prompt_with_resolved_scope(scope, before, after, changes, expected):
    config = b"prompts: {system: prompts/future.md}\n"
    parent = {"agent.yaml": config, **before}
    candidate = {"agent.yaml": config, **after}
    changed = {change.path for change in changes}
    editable = ScopeGuard(scope).resolve
    if expected is None:
        validate_scoped_resources(candidate, changed, parent=parent, editable=editable)
    else:
        with pytest.raises(ValueError) as failure:
            validate_scoped_resources(candidate, changed, parent=parent, editable=editable)
        assert str(failure.value) == f"{expected}: prompts/future.md"


def test_hidden_tool_reference_is_allowed_in_partial_scope():
    files = {"agent.yaml": b"tools: [hidden_tool]"}
    editable = ScopeGuard(ScopeSpec(("tools/**",), ("agent.yaml",))).resolve
    validate_scoped_resources(files, set(), parent=files, editable=editable)
