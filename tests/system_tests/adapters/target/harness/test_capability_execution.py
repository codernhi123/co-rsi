# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A Worker creates the prompt snapshot consumed by the real Harness Target."""

import json

import pytest

from corsi.adapters.target.harness.legacy import SnapshotHarness
from corsi.adapters.worker.liteagent import LiteAgentWorker
from corsi.adapters.worker.workspace.candidate_bridge import edit_candidate
from corsi.contracts.models import ScopeSpec
from corsi.harness.liteagent import materialize
from corsi.kernel.evaluation.evaluator import Task
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.liteagent_http import provider

pytestmark = pytest.mark.replay_e2e


def test_worker_edits_prompt_that_target_uses_from_candidate_snapshot(tmp_path, monkeypatch):
    marker = "WORKER_WRITTEN_SNAPSHOT_MARKER"
    source = materialize(tmp_path / "source")
    (source / "prompts/system.md").write_text("PARENT_SNAPSHOT_PROMPT")
    (source / "readme.txt").write_bytes(b"readonly")
    (source / "secret.txt").write_bytes(b"NO_ACCESS_WORKER_SENTINEL")
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "test"))
    parent = store.capture(
        source,
        [path.relative_to(source).as_posix() for path in source.rglob("*") if path.is_file()],
    )
    scope = ScopeGuard(ScopeSpec(("prompts/system.md",), ("readme.txt",), ("secret.txt",)))
    worker_done = False

    def transform(response):
        choice = response["choices"][0]
        if worker_done:
            choice.update(
                message=dict(role="assistant", content="42"),
                finish_reason="stop",
            )
        else:
            for tool in choice["message"].get("tool_calls", []):
                tool["function"]["arguments"] = json.dumps(
                    dict(path="prompts/system.md", content=marker),
                )

    with provider(editing=True, transform=transform) as (llm, requests):
        worker = LiteAgentWorker(llm, max_turns=3, timeout=30)
        with store.edit(parent, scope) as workspace:
            changed = edit_candidate(workspace, worker, "Update the system prompt")
            assert changed == ("prompts/system.md",)
            assert workspace.read_bytes("prompts/system.md") == marker.encode()
            child = store.create_candidate(parent, workspace).snapshot
        assert child.parent_id == parent.snapshot_id
        assert child.files["secret.txt"] == parent.files["secret.txt"]
        assert not worker.records[-1]["usage"].usage_unknown
        worker_calls = len(requests)
        assert worker_calls == 2
        assert "NO_ACCESS_WORKER_SENTINEL" not in str(requests)
        worker_done = True

        target = SnapshotHarness(tmp_path, "test-run", {"max_tokens": 128})
        task = Task("one", "content", "train", dict(prompt="Return 42"))
        monkeypatch.setenv("OPENAI_API_KEY", llm["api_key"])
        monkeypatch.setenv("OPENAI_BASE_URL", llm["base_url"])
        monkeypatch.setenv("MODEL_NAME", llm["model_name"])
        result = target.execute(child.snapshot_id, task, timeout=30)
    assert result["output"]["answer"] == "42"
    assert result["output"]["snapshot_id"] == child.snapshot_id
    evidence = json.loads((tmp_path / result["artifacts"][0]["path"]).read_bytes())
    assert evidence["snapshot_id"] == child.snapshot_id and evidence["answer"] == "42"
    assert result["token_usage"]["usage"] == dict(input_tokens=4, output_tokens=2)
    assert len(requests) == worker_calls + 1
    messages = requests[worker_calls]["messages"]
    assert marker in str(messages)
    assert "PARENT_SNAPSHOT_PROMPT" not in str(messages)
