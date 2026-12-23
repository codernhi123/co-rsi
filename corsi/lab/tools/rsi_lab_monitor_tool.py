# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tool: inspect runs, progress, metrics and log tails of the RSI platform."""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path
from typing import Any

from openjiuwen.core.foundation.tool import Tool, ToolCard

_CORE_PATH = Path(__file__).with_name("rsi_lab_core.py")
CORE_MODULE_NAME = (
    "rsi_lab_core_" + hashlib.sha256(str(_CORE_PATH.resolve()).encode() + _CORE_PATH.read_bytes()).hexdigest()[:16]
)


def _core() -> Any:
    module = sys.modules.get(CORE_MODULE_NAME)
    if module is not None:
        return module
    path = Path(__file__).with_name("rsi_lab_core.py")
    spec = importlib.util.spec_from_file_location(CORE_MODULE_NAME, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {path}")
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return sys.modules.setdefault(CORE_MODULE_NAME, loaded)


class RsiLabMonitorTool(Tool):
    """Read run list, one run's progress/metrics, or a bounded log tail."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="rsi_lab_monitor",
                name="rsi_lab_monitor",
                description=(
                    "观察 CO-RSI 实验进展：action=list 列出 local_runs 下的运行与状态；action=detail 返回单次运行的"
                    "阶段进度、尝试记录、Train/Gate/Test 指标、版本快照与 Token 用量；action=log 按字节偏移"
                    "增量读取某个运行的日志尾部（runtime.log / lab-run.log 等）。需配合 rsi-lab skill 使用。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "platform_root": {
                            "type": "string",
                            "description": "CO-RSI 项目根目录的绝对路径",
                        },
                        "action": {
                            "type": "string",
                            "enum": ["list", "detail", "log"],
                            "description": "list 列表；detail 单运行详情；log 日志尾部",
                        },
                        "name": {
                            "type": "string",
                            "description": "运行名，相对 local_runs/ 的路径，如 searchqa-smoke-1",
                        },
                        "file": {
                            "type": "string",
                            "description": "log 动作的日志名，默认 runtime.log",
                        },
                        "offset": {
                            "type": "integer",
                            "description": "log 动作的起始字节偏移，首次传 0",
                        },
                        "max_bytes": {
                            "type": "integer",
                            "description": "单次最多读取的字节数，默认 65536",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "list 动作最多返回的运行数，默认 100",
                        },
                    },
                    "required": ["platform_root", "action"],
                },
            )
        )

    @staticmethod
    async def invoke(inputs: Any, **kwargs: Any) -> dict[str, Any]:
        payload = inputs if isinstance(inputs, dict) else {}
        try:
            core = _core()
        except Exception as exc:  # noqa: BLE001 - loader failure must not crash
            return {"success": False, "code": "CORE_LOAD_FAILED", "error": str(exc)}
        action = str(payload.get("action") or "").strip()
        try:
            root = core.resolve_platform_root(payload.get("platform_root"))
            core.claim_workspace(root)
            if action == "list":
                limit = int(payload.get("limit") or 100)
                runs = core.discover_runs(root, limit=limit)
                return {
                    "success": True,
                    "platform_root": str(root),
                    "count": len(runs),
                    "runs": runs,
                }
            name = str(payload.get("name") or "").strip()
            if not name:
                return core.failure("NAME_REQUIRED", "detail / log 动作需要提供 name")
            if action == "detail":
                return core.describe_run(root, name)
            if action == "log":
                run_root, _container = core.resolve_run_root(root, name)
                return core.tail_log(
                    run_root,
                    str(payload.get("file") or "runtime.log"),
                    offset=int(payload.get("offset") or 0),
                    max_bytes=int(payload.get("max_bytes") or 65536),
                )
            return core.failure("ACTION_INVALID", f"不支持的 action：{action or '(空)'}")
        except Exception as exc:  # noqa: BLE001 - report as failed result
            return core.failure(getattr(exc, "code", "MONITOR_FAILED"), str(exc))

    async def stream(self, inputs: Any, **kwargs: Any):
        yield await self.invoke(inputs, **kwargs)
