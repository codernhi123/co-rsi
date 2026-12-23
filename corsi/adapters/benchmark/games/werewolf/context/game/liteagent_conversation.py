# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""An explicitly owned, text-only LiteAgent conversation, separate from edit Workers."""

import asyncio
import json
import uuid
from copy import deepcopy
from pathlib import Path

from corsi.harness.liteagent import LiteAgent


class LiteAgentConversation:
    """Keep native user/assistant messages for one owner until close.

    Failed or cancelled turns block further dispatch. They never silently create
    a new conversation. No tools or shared optimizer state are accepted.
    """

    def __init__(self, config, directory):
        self.config = deepcopy(config)
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=False)
        self.session_id = uuid.uuid4().hex
        self.messages, self.sequence = [], 0
        self.closed, self.failed = False, False
        self.lock = asyncio.Lock()

    async def ask(self, prompt, *, working_dir, timeout):
        async with self.lock:
            if self.closed or self.failed:
                raise RuntimeError("Conversation is closed or failed")
            self.sequence += 1
            try:
                result = await LiteAgent(dict(self.config, timeout=timeout), conversation_history=self.messages).run(
                    prompt, working_dir=working_dir
                )
                if result.status != "finished":
                    raise RuntimeError(result.error_message or "LiteAgent conversation turn failed")
                history = result.messages
                if not history or history[0].get("role") != "system":
                    raise ValueError("Native conversation did not return its history")
                self.messages = [dict(role=row["role"], content=row["content"]) for row in history[1:]]
                self._save()
                return result
            except BaseException:
                self.failed = True
                self._save()
                raise

    def _save(self):
        path = self.directory / "conversation.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(
                dict(
                    session_id=self.session_id,
                    sequence=self.sequence,
                    closed=self.closed,
                    failed=self.failed,
                    messages=self.messages,
                ),
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        temporary.replace(path)

    async def close(self):
        async with self.lock:
            self.closed = True
            self._save()
