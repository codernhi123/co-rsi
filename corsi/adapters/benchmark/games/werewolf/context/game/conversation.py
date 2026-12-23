# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One gameplay conversation per seat and match; never an optimizer session."""

import asyncio
import os
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

from .harness import publish


class Conversation:
    def __init__(self, backend, system, directory, model=None):
        if model is None:
            from .players import model_config

            model = model_config()
        self.backend, self.system, self.model = backend, system, model
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=False)
        self.identity = uuid.uuid4().hex
        self.session_id, self.sequence = None, 0
        self._jiuwen_timeout = None
        self.failed, self.closed = False, False
        self.lock = asyncio.Lock()
        # Native databases and imports perform many small filesystem operations.
        # Keep live gameplay state off the archive's Windows bind mount; only
        # bounded receipts and turn audits belong in the durable evidence tree.
        self._native_storage = (
            TemporaryDirectory(prefix="werewolf-jiuwen-") if backend in ("jiuwenswarm", "codex") else None
        )
        self.native_directory = Path(self._native_storage.name) if self._native_storage else self.directory
        self.workspace = self.native_directory / "workspace"
        self.workspace.mkdir()
        self.mini = None
        self.codex = None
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
        elif backend == "codex":
            from .codex_conversation import CodexConversation

            self.codex = CodexConversation(model, system, self.native_directory / "codex-session")
            self.session_id = self.codex.session_id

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
                elif self.codex:
                    answer, audit = await self.codex.ask(prompt, timeout)
                    self.session_id = self.codex.session_id
                elif self.backend == "jiuwenswarm":
                    # Native model configuration is immutable within a session.
                    # JS preparation consumes a different amount of time each
                    # turn; enforce that remainder outside the stable config.
                    if self._jiuwen_timeout is None:
                        self._jiuwen_timeout = timeout
                    async with asyncio.timeout(timeout):
                        answer, audit = await self._jiuwen(prompt, self._jiuwen_timeout, state)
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

    async def _jiuwen(self, prompt, timeout, state):
        from corsi.adapters.worker.continuous_session.manager import read_json
        from corsi.adapters.worker.jiuwenswarm.session import (
            JiuwenSwarmSessionDriver,
        )

        root = Path(os.environ.get("CORSI_JIUWEN_BACKEND", "/opt/corsi-backends/jiuwenswarm"))
        prompt_file = state / "prompt.md"
        prompt_file.write_text(prompt, encoding="utf-8")
        driver = dict(
            source_dir=str(root / "sources/jiuwenswarm"),
            core_source_dir=str(root / "sources/agent-core"),
            python_executable=str(root / "venv/bin/python"),
            api_key_env="OPENAI_API_KEY",
            base_url_env="OPENAI_BASE_URL",
            tools=[],
            instructions=self.system,
            timeout=timeout,
            preflight_timeout=min(45, timeout),
            max_tokens=self.model["max_tokens"],
            max_turns=2,
        )
        turn = dict(
            schema=1,
            scope_id=self.identity,
            binding=self.identity,
            backend="jiuwenswarm",
            attempt_id=f"gameplay-{self.sequence}",
            sequence=self.sequence,
            directory=str(self.native_directory),
            receipt_path=str(state / "receipt.json"),
            previous_session_id=self.session_id,
            parent_snapshot=self.identity,
            model=self.model["model_name"],
            max_product_bytes=1024 * 1024,
            history_policy="best_effort",
            driver=driver,
        )
        result = await JiuwenSwarmSessionDriver().arun_turn(turn, self.workspace, prompt_file, state)
        self.session_id = result["native_session_id"]
        receipt = read_json(state / "receipt.json")
        return result["answer"], dict(
            backend=self.backend,
            status="finished",
            error=None,
            usage=receipt["usage"],
            history_evidence=receipt["history_evidence"],
            lifecycle=receipt["lifecycle"],
        )

    async def close(self):
        async with self.lock:
            self.closed = True
            if self.mini:
                await self.mini.close()
            if self.codex:
                await self.codex.close()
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
