# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared test components for candidate factory."""

import dataclasses
import json
import sys

from corsi.contracts.models import Insight, OperatorContext, ScopeSpec
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


def config(script, backend="command", mode="edit", **kwargs):
    args = [str(script), backend, mode]
    if backend == "command":
        args += ["{prompt_file}", "{workspace}"]
    return dict(
        agent=dict(
            backend=backend,
            command=sys.executable,
            args=args,
            env=["EXTRA_TEST_TOKEN", "AGENTIC_TEST_PID_FILE"],
        ),
        **kwargs,
    )


def candidate(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    for name, content in dict(
        **{
            "main.py": "def solve():\n    return 1\n",
            "old.py": "old",
            "reference.txt": "read-only",
            "secret.txt": "not visible",
        }
    ).items():
        (seed / name).write_text(content)
    store = SnapshotStore(tmp_path / "store", FileRules(lambda _: True, "test"))
    parent = store.capture(seed, [p.name for p in seed.iterdir()])
    scope = ScopeSpec(("main.py", "new.py", "old.py"), ("reference.txt",))
    return store, parent, ScopeGuard(scope), scope


class _FakeState:
    def __init__(self, scope_spec=None, insights=()):
        self.scope_spec = scope_spec
        self._insights = tuple(insights)

    @staticmethod
    def records():
        return ()

    def insights(self):
        return self._insights


def context(scope, records):
    return OperatorContext(
        call_id="attempt-1",
        config=dict(scope=json.dumps(dataclasses.asdict(scope))),
        state=_FakeState(
            scope_spec=scope,
            insights=(
                Insight(
                    kind="pitfall",
                    summary="Previous mechanism failed; try another approach.",
                    evidence_ids=("attempt-0",),
                ),
            ),
        ),
        record=lambda name, value: records.setdefault(name, value),
    )


def alive(pid):
    from corsi.substrate.process.process_scope import ProcessProbe

    identity = ProcessProbe().identity(pid)
    return identity is not None and not identity["zombie"]
