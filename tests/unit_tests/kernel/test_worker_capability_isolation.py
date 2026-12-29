# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression tests for worker ctx.agent isolation, AgentClientAdapter security, and usage collection."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.contracts.models import ScopeSpec
from corsi.kernel.dispatch.worker_model import AgentClientAdapter, collect_usage
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import CandidateDirectory, ScopeViolation


class _FakeExternalClient:
    usage_protocol = "corsi.external-agent.v1"

    def __init__(self, handler):
        self._handler = handler
        self.calls = []

    async def invoke(self, **kwargs):
        self.calls.append(kwargs)
        return self._handler(**kwargs)


def test_agent_client_adapter_deduplicates_editable_and_uses_candidate_directory(tmp_path: Path):
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    (ws_dir / "prompts").mkdir()
    (ws_dir / "prompts" / "a.md").write_bytes(b"old")
    (ws_dir / "secret.txt").write_bytes(b"keep")
    guard = ScopeGuard(ScopeSpec(("prompts/**", "prompts/**"), ("secret.txt",)), guardrail_globs=("guard/**",))
    cand = CandidateDirectory(ws_dir, "root", guard, max_operations=2)

    def _handler(**kwargs):
        assert kwargs["editable"] == ["prompts/**"]
        assert kwargs["scope"]["guardrail_globs"] == ["guard/**"]
        return {"files": {"prompts/a.md": b"new", "secret.txt": b"keep"}}

    adapter = AgentClientAdapter(_FakeExternalClient(_handler))
    adapter.edit(cand, "improve prompt")
    assert (ws_dir / "prompts" / "a.md").read_bytes() == b"new"


def test_agent_client_adapter_rejects_readonly_mutation_and_symlink_escape(tmp_path: Path):
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    (ws_dir / "prompts").mkdir()
    (ws_dir / "prompts" / "a.md").write_bytes(b"old")
    (ws_dir / "ro.txt").write_bytes(b"fixed")

    scope = ScopeGuard(ScopeSpec(("prompts/**",), ("ro.txt",)), guardrail_globs=("guard/**",))

    adapter_ro = AgentClientAdapter(
        _FakeExternalClient(
            lambda **_kw: {"files": {"prompts/a.md": b"old", "ro.txt": b"tampered"}}
        )
    )
    with pytest.raises(ScopeViolation):
        adapter_ro.edit(ws_dir, "tamper", scope=scope)

    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"orig")
    link = ws_dir / "prompts" / "escape.md"

    def _symlink_handler(**_kw):
        link.symlink_to(outside)
        return {"files": {"prompts/a.md": b"old", "prompts/escape.md": b"pwned", "ro.txt": b"fixed"}}

    adapter_sym = AgentClientAdapter(_FakeExternalClient(_symlink_handler))
    with pytest.raises(ScopeViolation):
        adapter_sym.edit(ws_dir, "escape", scope=scope)
    assert outside.read_bytes() == b"orig"


def test_worker_does_not_inject_plain_llm_as_agent():
    worker_src = Path("corsi/kernel/dispatch/worker.py").read_text(encoding="utf-8")
    assert 'protocol == "corsi.external-agent.v1"' in worker_src
    assert 'guardrail_globs=guardrail_globs' in worker_src


def test_collect_usage_honors_stage_native_acp_and_metered_by_client(tmp_path: Path):
    exec_dir = tmp_path / "exec"
    run_one = exec_dir / "aaa"
    (run_one / "artifacts").mkdir(parents=True)
    (run_one / "request.json").write_text(
        json.dumps(
            {
                "execution_id": "run:1",
                "method": "run",
                "model": {"context": {"stage": "reflector"}},
            }
        ),
        encoding="utf-8",
    )
    (run_one / "artifacts" / "agentic-usage.json").write_text(
        json.dumps(
            {
                "backend": "opencode",
                "model": "m1",
                "attempt_id": "a1",
                "parent_snapshot": "p1",
            }
        ),
        encoding="utf-8",
    )
    (run_one / "artifacts" / "native-usage.json").write_text(
        json.dumps(
            {
                "input_tokens": 11,
                "output_tokens": 7,
                "complete": True,
                "usage_unknown": False,
            }
        ),
        encoding="utf-8",
    )

    run_two = exec_dir / "bbb"
    (run_two / "artifacts").mkdir(parents=True)
    (run_two / "request.json").write_text(
        json.dumps({"execution_id": "run:2", "method": "optimize"}),
        encoding="utf-8",
    )
    (run_two / "artifacts" / "agentic-usage.json").write_text(
        json.dumps(
            {
                "backend": "external",
                "model": "m2",
                "attempt_id": "a2",
                "parent_snapshot": "p2",
                "metered_by_client": True,
            }
        ),
        encoding="utf-8",
    )

    recorded = []

    class _Meter:
        def record(self, call_id, context, usage, **kwargs):
            recorded.append((call_id, context.stage, usage, kwargs))

        def restore(self, _facts):
            pass

    executor = SimpleNamespace(directory=exec_dir, coordinator=None)
    archive = SimpleNamespace(run_id="r1", directory=tmp_path)
    collect_usage(executor, archive, _Meter())

    assert len(recorded) == 1
    assert recorded[0][0] == "run:1:acp-native"
    assert recorded[0][1] == "reflector"
    assert recorded[0][2]["input_tokens"] == 11
    assert recorded[0][2]["output_tokens"] == 7
