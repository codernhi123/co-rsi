# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CANNBench probe sessions and delivery receipt assertions."""

import json
import time
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.cannbench.benchmark import CannBench
from corsi.adapters.worker.agentic.benchmark_tools import ToolSession
from corsi.contracts.benchmark_tools import ToolContext
from corsi.contracts.validation import InvalidOperatorOutput
from tests.unit_tests.adapters.benchmark.cannbench.product_inputs import inputs


@pytest.fixture(name="session")
def probe_session_fixture(tmp_path):
    dataset, source, _ = inputs(tmp_path)
    (dataset / "tasks/level1/exp/cases.yaml").write_text("cases: [{case_id: 1}]")
    files = {"project/" + p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob("*") if p.is_file()}
    files["project/csrc/op_kernel/kernel.cpp"] = b"old source"
    files["context/task.json"] = b'{"objective":"preserve semantics"}'
    root = tmp_path / "session"
    workspace, state = root / "workspace", root / "state"
    state.mkdir(parents=True)
    for name, data in files.items():
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    candidate = SimpleNamespace(
        list_paths=lambda: tuple(files),
        read_bytes=files.__getitem__,
        access=lambda p: "readonly" if p.startswith("context/") else "editable",
    )
    config = CannBench.resolve_config(
        dict(
            variant="fixed-operator",
            dataset_root=str(dataset),
            operators=["level1/exp"],
            train=1,
            val=1,
            test=0,
            mode="official",
            eval=dict(command="bash scripts/run_evaluation.sh", timeout=30),
        ),
        base_dir=None,
    )
    records = {}
    service = StageTools(workspace, root, candidate, config, files, records)
    path = workspace / "project/csrc/op_kernel/kernel.cpp"
    path.write_bytes(b"improved source")
    delivered = dict(files, **{"project/csrc/op_kernel/kernel.cpp": b"improved source"})
    return service, delivered, records


class StageTools:
    def __init__(self, workspace, root, candidate, config, original, records):
        self.original, self.records = original, records
        self.max_bytes = 1024 * 1024
        self.context = ToolContext(
            "optimize",
            workspace,
            time.monotonic() + 60,
            records.__setitem__,
            candidate,
            config,
            root,
            self.max_bytes,
        )
        self.bound = ToolSession(
            CannBench.stage_tools(config), ["profile", "compare_sources", "validate_public"], self.context
        )
        self.benchmark = CannBench(root / "private-profiling", "optimize", config, "probe", "probe", "probe")
        self.benchmark.directory.mkdir()

    @property
    def workspace(self):
        return self.bound.context.workspace

    @workspace.setter
    def workspace(self, workspace):
        from dataclasses import replace

        self.bound.context = replace(self.context, workspace=workspace)

    def call(self, tool, arguments):
        result = self.bound.dispatch(
            dict(method="tools/call", params=dict(name="benchmark_" + tool, arguments=arguments))
        )
        return json.loads(result["content"][0]["text"])


def check_delivery(service, files, policy="ablation"):
    from examples.cannbench.src.checks import check_artifact

    receipts = [row for key, row in service.records.items() if key.endswith("-result")]
    parent = SimpleNamespace(files=service.original, snapshot_id="parent")
    delivered = SimpleNamespace(files=files, snapshot_id="parent" if files == service.original else "delivered")
    result = check_artifact(
        parent,
        delivered,
        None,
        None,
        SimpleNamespace(),
        validation=policy,
        benchmark_tool_receipts=receipts,
    )
    if not result.accepted:
        raise InvalidOperatorOutput(result.reason)
