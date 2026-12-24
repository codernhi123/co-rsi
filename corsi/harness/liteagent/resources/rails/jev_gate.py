"""System-1 JEV verification gate AgentRail adapter for LiteAgent workspaces."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

try:
    from runtime.rail_base import AgentRail
except ImportError:
    from corsi.harness.liteagent.resources.runtime.rail_base import AgentRail


def _load_gate_module(root: Path):
    """Load workspace-local middleware/jev_gate.py so H-stage edits take effect live."""
    candidate = root / "middleware" / "jev_gate.py"
    if candidate.is_file():
        spec = importlib.util.spec_from_file_location("corsi_workspace_jev_gate", candidate)
        if spec is not None and spec.loader is not None:
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    from corsi.harness.liteagent.resources.middleware import jev_gate as fallback

    return fallback


def _parse_args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


class Rail(AgentRail):
    """Bridges LiteAgent AgentRail lifecycle callbacks to System-1 JEV gate hooks."""

    def __init__(self, root: Path | str | None = None, config: dict | None = None) -> None:
        self._root = Path(root) if root is not None else None
        self._config = dict(config or {})

    def _module(self, agent_ctx):
        root = self._root or Path(agent_ctx.workspace.root)
        return _load_gate_module(root)

    async def before_tool_call(self, ctx) -> None:
        agent_ctx = ctx.config["context"]
        mod = self._module(agent_ctx)
        hook = getattr(mod, "before_tool", None)
        if hook is None:
            return
        result = await hook(ctx.inputs.tool_name, _parse_args(ctx.inputs.tool_args), agent_ctx)
        if isinstance(result, dict) and result.get("action") == "skip":
            agent_ctx.state["_jev_skip_tool_result"] = str(result.get("result", ""))

    async def after_tool_call(self, ctx) -> None:
        agent_ctx = ctx.config["context"]
        mod = self._module(agent_ctx)
        hook = getattr(mod, "after_tool", None)
        if hook is None:
            return
        current = ctx.inputs.tool_msg.content if ctx.inputs.tool_msg is not None else ""
        result = await hook(
            ctx.inputs.tool_name,
            _parse_args(ctx.inputs.tool_args),
            current,
            agent_ctx,
        )
        if isinstance(result, dict) and "result" in result and ctx.inputs.tool_msg is not None:
            ctx.inputs.tool_msg.content = str(result["result"])

    async def after_model_call(self, ctx) -> None:
        response = ctx.inputs.response
        if response is None or getattr(response, "tool_calls", None):
            return
        answer = (getattr(response, "content", None) or "").strip()
        if not answer:
            return
        agent_ctx = ctx.config["context"]
        mod = self._module(agent_ctx)
        hook = getattr(mod, "before_final", None)
        if hook is None:
            return
        result = await hook(answer, agent_ctx)
        if isinstance(result, dict) and result.get("action") == "continue":
            agent_ctx.state["_jev_final_continues"] = int(agent_ctx.state.get("_jev_final_continues", 0)) + 1
            agent_ctx.state["_jev_continue_feedback"] = str(
                result.get("feedback") or "Verify your evidence and run another targeted check before answering."
            )
