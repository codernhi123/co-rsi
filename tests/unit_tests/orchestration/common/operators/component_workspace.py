# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared test components for component evolution fixtures."""

from corsi.contracts.models import FileState, ScopeSpec
from corsi.harness.components import rules
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot


def config(**overrides):
    return dict(
        policy=dict(
            strategy="component_rca",
            editable=["code", "tool", "config"],
            readonly=["prompt", "skill"],
            **overrides,
        ),
        declarations=rules(),
    )


def workspace(tmp_path):
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "test"))
    root = store.save(
        build_snapshot(
            {
                "runtime/agent.py": FileState(b"answer = 'old'\n"),
                "tools/a.py": FileState(b"value = 1\n"),
                "agent.yaml": FileState(b"tools: []\n"),
                "prompts/system.md": FileState(b"fixed"),
                "skills/main.md": FileState(b"empty"),
            }
        )
    )
    scope = ScopeGuard(ScopeSpec(["runtime/**", "tools/**", "agent.yaml"], ["prompts/**", "skills/**"]))
    return store, root, scope
