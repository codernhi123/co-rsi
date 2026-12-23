# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resource scope and the public snapshot bridge at the subprocess boundary."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from corsi.adapters.target.harness.agent import AgentTarget
from corsi.contracts.models import ScopeSpec
from corsi.harness.jiuwenswarm import materialize_benchmark, materialize_smoke, runner
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import (
    FileRules,
    FileState,
    SnapshotStore,
    build_snapshot,
)


def _files(root):
    return {
        path.relative_to(root).as_posix(): FileState(path.read_bytes()) for path in root.rglob("*") if path.is_file()
    }


def test_agent_target_consumes_each_snapshot_and_preserves_legacy_zero_skills(tmp_path, monkeypatch):
    source = tmp_path / "upstream"
    template = source / "jiuwenswarm/resources/config.yaml"
    template.parent.mkdir(parents=True)
    template.write_text(
        yaml.safe_dump(
            {
                "rsi": {},
                "symphony": {"evolution": {"flow": {}}},
                "react": {"evolution": {}, "ttse": {}},
                "memory": {},
                "task_memory": {},
                "modes": {"agent": {"memory": {}}},
                "auto_recap": {},
            }
        )
    )
    observed = []

    class FixtureProcess:
        cleanup_error = None
        process = SimpleNamespace(returncode=0)
        state = {"scope_closed": True, "process_exited": True}

        def __init__(self):
            self.stdout = b""
            self.stderr = b""

        async def execute(self, argv, payload, *, env, **kwargs):
            request = json.loads(payload)
            workspace = Path(env["JIUWENSWARM_DATA_DIR"]) / "agent/workspace/skills"
            content = {name: (workspace / name / "SKILL.md").read_text() for name in request["skills"]}
            observed.append((request, content, workspace))
            identity = dict(schema_version="0.1", request_id=request["request_id"], session_id="fixture")
            rows = [
                dict(
                    identity,
                    type="event",
                    sequence=0,
                    event_type="chat.final",
                    payload={"content": "42"},
                ),
                dict(
                    identity,
                    type="result",
                    sequence=1,
                    status="completed",
                    exit_code=0,
                    usage=dict(input_tokens=5, output_tokens=2, total_tokens=7, model_calls=1),
                ),
            ]
            self.stdout = "\n".join(map(json.dumps, rows)).encode()
            self.stderr = b""
            return self.stdout, self.stderr

    monkeypatch.setattr(runner, "verify_source", AsyncMock())
    monkeypatch.setattr(runner, "ProcessRun", FixtureProcess)
    for key, value in dict(
        OPENAI_API_KEY="fixture-key", OPENAI_BASE_URL="http://localhost", MODEL_NAME="fixture"
    ).items():
        monkeypatch.setenv(key, value)
    run_dir = tmp_path / "run"
    store = SnapshotStore(run_dir, FileRules(lambda _: True, "test"))
    legacy = materialize_smoke(tmp_path / "legacy")
    base = materialize_benchmark(tmp_path / "base")
    skill = "skills/strict_output/SKILL.md"
    task = SimpleNamespace(public_input={"prompt": "Question"}, task_id="task", content_id="content", repetition=0)
    target = AgentTarget(
        run_dir,
        "test",
        dict(backend="jiuwenswarm", source_dir=str(source), python_executable=sys.executable),
    )
    for label, files in (("legacy", _files(legacy)), ("A", _files(base)), ("B", _files(base))):
        files["prompts/system.md"] = FileState(f"prompt-{label}".encode())
        files[skill] = FileState(f"---\nname: strict_output\ndescription: Fixture\n---\nbody-{label}".encode())
        target.validate_candidate(files)
        snapshot = store.save(build_snapshot(files))
        result = target.execute(snapshot.snapshot_id, task, timeout=5)
        assert result["output"]["snapshot_id"] == snapshot.snapshot_id
        assert result["output"]["task_id"] == "task"
        assert result["token_usage"]["usage"] == {"input_tokens": 5, "output_tokens": 2}
        assert result["output"]["answer"] == "42"
        request, registered, workspace = observed[-1]
        assert request["agent"]["instructions"] == f"prompt-{label}"
        assert request["skills"] == request["agent"]["skills"] == ([] if label == "legacy" else ["strict_output"])
        assert registered == ({} if label == "legacy" else {"strict_output": files[skill].content.decode()})
        assert not workspace.exists()

    editable = ScopeGuard(ScopeSpec([skill]))
    with store.edit(snapshot, editable) as candidate:
        (candidate.path / skill).write_text("missing front matter")
        with pytest.raises(ValueError, match="Invalid Skill front matter"):
            store.create_candidate(snapshot, candidate, validate=target.validate_candidate)
