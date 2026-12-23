# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tool: read the RSI evaluation platform catalog (benchmarks, operators, presets)."""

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


class RsiLabCatalogTool(Tool):
    """List selectable benchmarks, operator components and experiment presets."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="rsi_lab_catalog",
                name="rsi_lab_catalog",
                description=(
                    "读取 CO-RSI 测评平台的可选清单：benchmark 场景、六大算子阶段的组件、"
                    "实验 YAML 预设、已有运行数量，以及 docker/镜像/.env 等执行环境检查结果。"
                    "准备新建 RSI 实验前先用它确认可选项与运行条件。需配合 rsi-lab skill 使用。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "platform_root": {
                            "type": "string",
                            "description": "CO-RSI 项目根目录的绝对路径",
                        },
                    },
                    "required": ["platform_root"],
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
        try:
            root = core.resolve_platform_root(payload.get("platform_root"))
            core.claim_workspace(root)
            return core.build_catalog(root)
        except Exception as exc:  # noqa: BLE001 - report as failed result
            return core.failure(getattr(exc, "code", "CATALOG_FAILED"), str(exc))

    async def stream(self, inputs: Any, **kwargs: Any):
        yield await self.invoke(inputs, **kwargs)
