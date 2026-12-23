# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The common resource Filter delegates to the selected scoped validator."""

from corsi.contracts.interfaces import FilterContext
from corsi.contracts.models import ScopeSpec
from corsi.orchestration.operator.filter.resource_guard import ResourceGuard


def test_scoped_filter_uses_only_selected_harness(monkeypatch):
    from types import SimpleNamespace

    from corsi.harness.liteagent import scoped_resources

    def reject(*args, **kwargs):
        raise ValueError("LiteAgent-only rule")

    ctx = FilterContext(
        call_id="filter",
        scope=ScopeSpec(("AGENTS.md", "codex-rs/**"), ("agent.yaml",)),
        inputs=dict(candidate_values={}, reference_values=[]),
    )
    with monkeypatch.context() as patch:
        patch.setattr(scoped_resources, "validate_scoped_resources", reject)
        candidate = SimpleNamespace(files={"AGENTS.md": b"instructions"})
        assert ResourceGuard(backend="codex").check(candidate, candidate, [], None, ctx).accepted
        verdict = ResourceGuard(backend="liteagent").check(candidate, candidate, [], None, ctx)
        assert not verdict.accepted and verdict.reason == "LiteAgent-only rule"
