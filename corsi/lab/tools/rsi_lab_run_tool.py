# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tool: create an experiment preset and launch the prepare → init → run pipeline."""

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


class RsiLabRunTool(Tool):
    """Write a new experiment YAML and start or stop its docker pipeline."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="rsi_lab_run",
                name="rsi_lab_run",
                description=(
                    "在 CO-RSI 平台上新建实验并运行：action=create_experiment 按模板 + 组件覆盖 + "
                    "Train/Validation/Test 数量在工作目录生成 YAML；action=start 用 docker "
                    "使用 corsi prepare 准备输入，再用 corsi run --resume 启动"
                    "（run 会调用真实模型并产生费用，默认 dry_run 展示命令，"
                    "确认后必须传 confirm=true）；action=adopt 接管已经运行的容器，需 name、container、run_dir；"
                    "action=stop 终止已登记的运行。需配合 rsi-lab skill 使用。"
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
                            "enum": ["create_experiment", "start", "adopt", "stop"],
                            "description": (
                                "create_experiment 生成配置；start 启动流水线；"
                                "adopt 接管容器；stop 终止运行"
                            ),
                        },
                        "container": {"type": "string", "description": "adopt：已有容器名或 ID"},
                        "run_dir": {
                            "type": "string",
                            "description": "adopt：容器内正式 CO-RSI 归档目录绝对路径",
                        },
                        "base": {
                            "type": "string",
                            "description": (
                                "create_experiment 的模板配置，如 examples/searchqa/recipe.yaml"
                            ),
                        },
                        "name": {
                            "type": "string",
                            "description": "实验名 / 运行名，小写字母数字与 - _ .，同时作为输出目录名",
                        },
                        "run_name": {
                            "type": "string",
                            "description": "start 时的运行目录名，默认沿用 name",
                        },
                        "operators": {
                            "type": "object",
                            "description": "阶段到算子名的覆盖，如 {optimize: agentic_mutator}；不覆盖的阶段不要写",
                        },
                        "counts": {
                            "type": "object",
                            "description": "benchmark 题量覆盖，如 {train: 8, val: 4, test: 4}",
                        },
                        "max_attempts": {
                            "type": "integer",
                            "description": "候选尝试上限（loop.max_attempts）",
                        },
                        "token_limit": {
                            "type": "integer",
                            "description": "整轮 Token 软预算（loop.budget.token_limit）",
                        },
                        "experiment": {
                            "type": "string",
                            "description": "start 使用目录返回的实验配置标识",
                        },
                        "image": {
                            "type": "string",
                            "description": "可选 Docker 镜像（默认空，走零镜像 os_light / ACP）",
                        },
                        "env_file": {
                            "type": "string",
                            "description": "模型凭证 .env 路径，默认查找 Lab 工作目录和仓库配置",
                        },
                        "steps": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "要执行的步骤子集，默认 [prepare, init, run]；恢复可只传 [run]",
                        },
                        "dry_run": {
                            "type": "boolean",
                            "description": "默认 true，只返回将执行的 docker 命令，不启动容器",
                        },
                        "confirm": {
                            "type": "boolean",
                            "description": "真正运行会调用模型并产生费用，必须显式传 true",
                        },
                        "overwrite": {
                            "type": "boolean",
                            "description": "create_experiment 时是否覆盖同名实验 YAML",
                        },
                    },
                    "required": ["platform_root", "action"],
                },
            )
        )

    @staticmethod
    async def invoke(inputs: Any, **kwargs: Any) -> dict[str, Any]:
        payload = dict(inputs) if isinstance(inputs, dict) else {}
        try:
            core = _core()
        except Exception as exc:  # noqa: BLE001 - loader failure must not crash
            return {"success": False, "code": "CORE_LOAD_FAILED", "error": str(exc)}
        action = str(payload.get("action") or "").strip()
        try:
            root = core.resolve_platform_root(payload.get("platform_root"))
            core.claim_workspace(root)
            if action == "create_experiment":
                return core.create_experiment(root, payload)
            if action == "start":
                if payload.get("run_name") is None:
                    payload["run_name"] = payload.get("name")
                if payload.get("experiment") is None:
                    payload["experiment"] = payload.get("name")
                return core.start_run(root, payload)
            if action == "stop":
                return core.stop_run(root, str(payload.get("run_name") or payload.get("name") or ""))
            if action == "adopt":
                return core.adopt_run(root, payload)
            return core.failure("ACTION_INVALID", f"不支持的 action：{action or '(空)'}")
        except Exception as exc:  # noqa: BLE001 - report as failed result
            return core.failure(getattr(exc, "code", "RUN_FAILED"), str(exc))

    async def stream(self, inputs: Any, **kwargs: Any):
        yield await self.invoke(inputs, **kwargs)
