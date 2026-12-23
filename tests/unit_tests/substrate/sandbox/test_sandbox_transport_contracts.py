# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated sandbox edit bridge, physical call cap, and streaming gateway transport contracts."""

import base64
from types import SimpleNamespace

import pytest

from corsi.adapters.target.harness.legacy import SnapshotHarness
from corsi.adapters.worker.client import AgentClient
from corsi.harness.harness_options import native_options, normalize_native


@pytest.mark.parametrize("defect", ["stale", "overlap"])
def test_external_edit_bridge_rejects_invalid_results_before_writeback(tmp_path, monkeypatch, defect):
    from corsi.substrate.sandbox.agentic import execute_edit

    root = tmp_path / "edit"
    (root / "workspace").mkdir(parents=True)
    (root / "state").mkdir()
    original = root / "workspace/main.py"
    original.write_text("before")
    records = {}
    context = SimpleNamespace(
        config={"run_id": "edit-test"},
        call_id="edit-task",
        record=lambda name, value: records.setdefault(name, value),
    )

    def execute(request):
        audit = base64.b64encode(b'{"violations":[],"records":[]}').decode()
        return dict(
            run_id=request["run_id"],
            execution_id="old-execution" if defect == "stale" else request["execution_id"],
            task_id=request["task_id"],
            cleanup_confirmed=True,
            result=dict(
                timed_out=False,
                exit_code=0,
                audit={"corsi-gateway-audit.json": audit},
                files={"workspace/main.py": "YWZ0ZXI=", "workspace/main.py/child": "YmFk"},
            ),
        )

    monkeypatch.setattr(
        "corsi.substrate.sandbox.agentic.client_from_environment", lambda: SimpleNamespace(execute=execute)
    )
    reason = "different sandbox execution" if defect == "stale" else "overlapping files"
    with pytest.raises(ValueError, match=reason):
        execute_edit(
            dict(timeout=20, sandbox=dict(image="test", gateway_ref="fixture")),
            dict(argv=["editor"], workspace=str(root / "workspace"), stdin=None),
            root,
            context,
        )
    assert original.read_text() == "before"


def test_explicit_physical_cap_is_effective_for_existing_liteagent_gateway():
    from corsi.harness.liteagent.runner import LiteAgentAdapter

    worker = AgentClient.normalize_config(
        dict(model_api="chat_completions", upstream_stream=True, max_turns=1, max_calls=4),
        base_dir=None,
    )
    assert worker["max_calls"] == 4
    target = normalize_native(dict(container_image="fixture:mini", max_calls=4), None)
    adapter = LiteAgentAdapter(dict(model_name="fixture"), **native_options(target))
    assert adapter.max_calls == 4
    direct = normalize_native(dict(max_calls=4), None)
    assert LiteAgentAdapter(dict(model_name="fixture"), **native_options(direct)).max_calls == 4


def test_target_streaming_cannot_bypass_trusted_gateway():
    with pytest.raises(ValueError, match="requires the trusted gateway"):
        SnapshotHarness.normalize_config(dict(model_api="chat_completions", upstream_stream=True), base_dir=None)
