# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One gameplay conversation per seat and match; never an optimizer session."""

import asyncio
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

from .harness import publish


class Conversation:
    def __init__(self, backend, system, directory, model=None, *, adapter_command=None, gateway_url=None):
        if model is None:
            from .players import model_config

            model = model_config()
        self.backend, self.system, self.model = backend, system, model
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=False)
        self.identity = uuid.uuid4().hex
        self.session_id, self.sequence = None, 0
        self.failed, self.closed = False, False
        self.lock = asyncio.Lock()
        # Native runtimes perform many small filesystem operations. Keep live
        # gameplay state off bind mounts; persist bounded receipts in evidence.
        self._native_storage = (
            TemporaryDirectory(prefix=f"werewolf-{backend}-") if backend != "liteagent" else None
        )
        self.native_directory = Path(self._native_storage.name) if self._native_storage else self.directory
        self.workspace = self.native_directory / "workspace"
        self.workspace.mkdir()
        self.mini = None
        self.acp = None
        if backend == "liteagent":
            from corsi.harness.liteagent import materialize_benchmark

            from .liteagent_conversation import LiteAgentConversation

            resources = materialize_benchmark(self.directory / "resources", profile="text")
            (resources / "prompts/system.md").write_text(system, encoding="utf-8")
            self.mini = LiteAgentConversation(
                dict(source_dir=str(resources), llm=dict(model, model_api="chat_completions"), max_turns=2),
                self.directory / "mini-session",
            )
            self.session_id = self.mini.session_id
        else:
            from corsi.harness.registry import HARNESSES

            if backend not in HARNESSES:
                raise ValueError("Unknown gameplay backend")
            from .acp_conversation import AcpConversation

            self.acp = AcpConversation(
                backend,
                model,
                system,
                self.native_directory / f"{backend}-acp-session",
                adapter_command=adapter_command,
                gateway_url=gateway_url,
            )
            self.session_id = self.acp.session_id

    async def ask(self, prompt, timeout):
        async with self.lock:
            if self.closed or self.failed:
                raise RuntimeError("Player conversation is closed or failed; no automatic reset")
            self.sequence += 1
            state = self.directory / f"turn-{self.sequence:04d}"
            state.mkdir()
            try:
                if self.mini:
                    result = await self.mini.ask(prompt, working_dir=self.workspace, timeout=timeout)
                    answer = result.output
                    audit = dict(
                        backend=self.backend,
                        error=None,
                        status=result.status,
                        usage=result.usage,
                        trace_events=result.trace_events,
                    )
                elif self.acp:
                    answer, audit = await self.acp.ask(prompt, timeout)
                    self.session_id = self.acp.session_id
                else:
                    raise ValueError("Unknown gameplay backend")
                audit.update(
                    session_id=self.session_id,
                    session_owner=self.identity,
                    session_role="gameplay",
                    sequence=self.sequence,
                    resumed=self.sequence > 1,
                )
                publish(state / "session.json", audit)
                return answer, audit
            except BaseException:
                self.failed = True
                publish(
                    state / "session.json",
                    dict(
                        session_id=self.session_id,
                        session_owner=self.identity,
                        session_role="gameplay",
                        sequence=self.sequence,
                        failed=True,
                        reset=False,
                    ),
                )
                raise

    async def close(self):
        async with self.lock:
            self.closed = True
            if self.mini:
                await self.mini.close()
            if self.acp:
                await self.acp.close()
            if self._native_storage:
                self._native_storage.cleanup()
            publish(
                self.directory / "closed.json",
                dict(
                    session_id=self.session_id,
                    session_owner=self.identity,
                    session_role="gameplay",
                    sequence=self.sequence,
                    closed=True,
                    failed=self.failed,
                ),
            )
