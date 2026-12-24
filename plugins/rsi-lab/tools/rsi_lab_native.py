# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Create visible Jiuwen resources through the SDK; chat stays on its public channel."""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path


class NativeSessions:
    def __init__(self, core, client, loop, user_id=None, envelope=None):
        self.core, self.client, self.loop, self.user_id = core, client, loop, user_id
        self.envelope = envelope or self._envelope

    @staticmethod
    def _envelope(method, params, user_id):
        try:
            from jiuwenswarm.common.e2a.request_wire import e2a_from_agent_fields
        except ImportError:
            from jiuwenswarm.common.e2a.gateway_normalize import e2a_from_agent_fields
        from jiuwenswarm.common.schema.message import ReqMethod

        return e2a_from_agent_fields(
            request_id="rsi-" + uuid.uuid4().hex,
            channel_id="web",
            user_id=user_id,
            session_id="",
            req_method=ReqMethod(method),
            params=params,
            is_stream=False,
            timestamp=time.time(),
        )

    async def _request(self, method, params):
        client = self.client.get("value") if isinstance(self.client, dict) else self.client
        if client is None:
            raise RuntimeError("Jiuwen 原生 Agent 服务不可用")
        result = await client.send_request(self.envelope(method, params, self.user_id))
        if not result.ok or not isinstance(result.payload, dict) or result.payload.get("success") is False:
            raise RuntimeError(f"Jiuwen 未接受 {method}：{result.payload}")
        return result.payload

    async def ensure_session(self, directory):
        """Return the work directory's persistent session, creating missing resources.

        Reject receipts owned by another user and propagate SDK failures. The project
        receipt is written before session creation so a retry can reuse the project.
        """
        directory = Path(directory)
        receipt = directory / "native-session.json"
        state = self.core.read_managed_json(receipt) or {}
        if state and state.get("user_id") != self.user_id:
            raise RuntimeError("该原生会话属于其他用户，请在原桌面会话中继续")
        if state.get("project_id") and state.get("session_id"):
            return state
        status = self.core.read_managed_json(directory / "status.json") or {}
        raw_workspace = status.get("workspace_dir")
        workspace = Path(raw_workspace).resolve() if raw_workspace else directory / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        title = state.get("title") or (
            f"CO-RSI 助手 · {str(status['id'])[:6]}"
            if status.get("kind") == "interactive"
            else f"CO-RSI 数据集 · {status.get('slug', 'dataset')} · {str(status['id'])[:6]}"
        )
        if not state.get("project_id"):
            project = await self._request(
                "project.create", dict(name=title, project_dir=str(workspace), work_mode="code")
            )
            if not project.get("project_id"):
                raise RuntimeError("Jiuwen 未返回原生项目 ID")
            state.update(project_id=project["project_id"], title=title, user_id=self.user_id)
            self.core.write_managed_json(receipt, state)
        session = await self._request(
            "session.create",
            dict(
                create_token=status["id"],
                mode="agent.code.normal",
                work_mode="code",
                title=title,
                persist_session=True,
                is_swarm=False,
                project_id=state["project_id"],
                project_dir=str(workspace),
                view_id=uuid.uuid4().hex,
            ),
        )
        if not session.get("session_id"):
            raise RuntimeError("Jiuwen 未返回持久化会话 ID")
        state.update(session_id=session["session_id"], progress="已创建桌面任务", tool_calls=0)
        self.core.write_managed_json(receipt, state)
        return state

    def launcher(self, chat):
        """Bridge an existing worker thread to the host event loop, never a new loop."""

        def launch(directory, gateway_port, *, action="run"):
            if (Path(directory) / "agent-session.json").is_file():
                raise RuntimeError("该助手会话由独立 Lab 创建，请在原入口继续或新建任务")
            if action != "cancel":
                future = asyncio.run_coroutine_threadsafe(self.ensure_session(directory), self.loop)
                try:
                    future.result(timeout=45)
                except TimeoutError as exc:
                    # The host may still complete creation; its receipt remains
                    # authoritative for a retry. Never submit duplicate chat here.
                    raise RuntimeError("原生任务创建尚未确认，请稍后查看桌面任务") from exc
            return chat(directory, gateway_port, action=action)

        return launch
