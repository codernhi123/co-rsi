# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Text-only official Codex SDK thread owned by one gameplay participant."""

import asyncio
import secrets
import sys
import threading
from copy import deepcopy
from http.server import ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path

from corsi.harness.codex import release_identity
from corsi.harness.codex.runtime.assembly import sdk_request


class CodexConversation:
    """Keep an official native thread; never reuse an optimizer's home or thread."""

    def __init__(self, model, instructions, directory):
        self.model, self.instructions = deepcopy(model), instructions
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=False)
        self.workspace = self.directory / "workspace"
        self.workspace.mkdir()
        self.private = self.directory / "private"
        (self.private / "codex").mkdir(parents=True, mode=0o700)
        self.sdk = self.thread = None
        self.gateway = self.server = self.server_thread = None
        self.session_id = None
        self.closed = self.failed = False
        self.lock = asyncio.Lock()

    async def _start(self):
        from openai_codex import ApprovalMode, AsyncCodex, CodexConfig, Sandbox

        expected = release_identity()["version"]
        if any(version(name) != expected for name in ("openai-codex", "openai-codex-cli-bin")):
            raise ValueError("Codex SDK/runtime differ from the pinned release")
        from corsi.substrate.sandbox.gateways.chat import handler

        from .codex_text_gateway import TextResponsesGateway

        token = secrets.token_urlsafe(32)
        self.gateway = TextResponsesGateway(
            dict(
                llm=dict(self.model, max_tokens=self.model.get("max_tokens")),
                max_calls=sys.maxsize,
                timeout=120,
                downstream_sse=True,
            ),
            self.private / "gateway-audit.json",
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler(self.gateway, token))
        self.server.daemon_threads = True
        self.server_thread = threading.Thread(
            target=self.server.serve_forever, kwargs=dict(poll_interval=0.05), daemon=True
        )
        self.server_thread.start()
        local_model = dict(self.model, base_url=f"http://127.0.0.1:{self.server.server_port}/v1", api_key=token)
        request, env = sdk_request(self.private, self.workspace, "", local_model, broker_owned=False)
        controls = {
            "features.shell_tool": False,
            "features.unified_exec": False,
            "features.view_image": False,
            "features.apps": False,
            "features.multi_agent": False,
            "features.multi_agent_v2": False,
            "features.remote_plugin": False,
            "web_search": "disabled",
        }
        import json

        control_overrides = [f"{key}={json.dumps(value)}" for key, value in controls.items()]
        overrides = request["overrides"] + control_overrides
        self.sdk = AsyncCodex(CodexConfig(cwd=str(self.workspace), config_overrides=tuple(overrides), env=env))
        await self.sdk.__aenter__()
        self.thread = await self.sdk.thread_start(
            cwd=str(self.workspace),
            model=self.model["model_name"],
            ephemeral=True,
            approval_mode=ApprovalMode.deny_all,
            sandbox=Sandbox.read_only,
            base_instructions=self.instructions,
        )
        self.session_id = self.thread.id

    async def _shutdown(self):
        if self.sdk is None and self.server is None:
            return
        sdk, self.sdk = self.sdk, None

        async def finish():
            try:
                if sdk is not None:
                    await sdk.close()
            finally:
                if self.gateway is not None:
                    await asyncio.to_thread(self.gateway.settle, 1)
                if self.server is not None:
                    await asyncio.to_thread(self.server.shutdown)
                    await asyncio.to_thread(self.server.server_close)
                    await asyncio.to_thread(self.server_thread.join, 2)
                    self.server = None
                if self.gateway is not None and not self.gateway.idle.is_set():
                    raise RuntimeError("Text model transport did not stop")
                if self.server_thread is not None and self.server_thread.is_alive():
                    raise RuntimeError("Text model server did not stop")

        cleanup = asyncio.create_task(finish())
        try:
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    continue
            cleanup.result()
        except BaseException as exc:
            from corsi.kernel.evaluation.evaluator import ExecutionUncertain

            raise ExecutionUncertain("Official Codex player cleanup unconfirmed") from exc

    async def ask(self, prompt, timeout):
        async with self.lock:
            if self.closed or self.failed:
                raise RuntimeError("Codex conversation is closed or failed")
            try:
                async with asyncio.timeout(timeout):
                    if self.sdk is None:
                        await self._start()
                    self.gateway.config["timeout"] = timeout
                    identity = self.thread.id
                    result = await self.thread.run(prompt)
                    if self.thread.id != identity or result.status.value != "completed":
                        raise RuntimeError("Official Codex native thread did not complete")
                usage = result.usage.model_dump(mode="json") if result.usage else {}
                return result.final_response or "", dict(
                    backend="codex",
                    status="finished",
                    error=None,
                    native_session_id=self.thread.id,
                    usage=usage,
                    runtime="official-codex-sdk",
                )
            except BaseException:
                self.failed = True
                await self._shutdown()
                raise

    async def close(self):
        async with self.lock:
            self.closed = True
            await self._shutdown()
