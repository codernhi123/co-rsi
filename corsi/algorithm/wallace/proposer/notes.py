# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""NoteWriter: generates a draw's pre-edit hypothesis and post-edit explanation."""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from corsi.algorithm.wallace.digester.cleaner import Wrapper
from corsi.algorithm.wallace.surfaces import HarnessSurfaces
from corsi.substrate.metering.llm_meter import BudgetExhausted

from .explanation import build_explanation_messages, parse_explanation
from .hypothesis import build_hypothesis_messages, parse_hypothesis
from .model_bridge import error_message

ModelCall = Callable[..., Awaitable[str]]

_HYPOTHESIS_FILE = "hypothesis"
_EXPLANATION_FILE = "explanation"
_EXPLANATION_ROUNDS = 2


class NoteWriter:
    """Writes one draw's hypothesis (before edits) and explanation (after checks, up to 2 rounds)."""

    def __init__(
        self,
        *,
        call: ModelCall,
        max_item_chars: int = 8_000,
        max_diff_chars: int = 24_000,
        max_skill_chars: int | None = None,
    ) -> None:
        self.call = call
        self.max_item_chars = max_item_chars
        self.max_diff_chars = max_diff_chars
        self.max_skill_chars = max_skill_chars

    async def hypothesis(
        self,
        *,
        node_id: str,
        surfaces: HarnessSurfaces,
        parent_results: Mapping[str, Mapping[str, Any]],
        focus_task_ids: Sequence[str],
        digests: Mapping[str, str],
        folder: Path | None = None,
        record: dict[str, Any] | None = None,
        wrapper: Wrapper | None = None,
    ) -> str:
        """Write claims about what ``node_id`` gets wrong from focus digests; empty string on skip/failure."""
        entry: dict[str, Any] = {}
        if record is not None:
            record["hypothesis"] = entry
        focus = sorted(focus_task_ids)
        if not any(str(digests.get(task_id) or "").strip() for task_id in focus):
            entry.update({"status": "skipped", "reason": "no focus task has a digest"})
            return ""
        try:
            messages = build_hypothesis_messages(
                node_id=node_id,
                surfaces=surfaces,
                parent_results=parent_results,
                focus=focus,
                digests=digests,
                max_item_chars=self.max_item_chars,
                max_skill_chars=self.max_skill_chars,
                wrapper=wrapper,
            )
            text = await self._call_until_read(
                messages,
                parse_hypothesis,
                stage="hypothesize",
                name=_HYPOTHESIS_FILE,
                folder=folder,
                entry=entry,
            )
        except BudgetExhausted:
            raise
        except Exception as exc:
            entry.update({"status": "failed", "error": error_message(exc)})
            return ""
        entry.update({"status": "written", "text": text})
        return text

    async def explanation(
        self,
        *,
        node_id: str,
        derived_from_id: str,
        surfaces: HarnessSurfaces,
        diff_text: str,
        hypothesis: str,
        notes: Sequence[Mapping[str, Any]],
        summaries: Sequence[Mapping[str, Any]],
        folder: Path | None = None,
        record: dict[str, Any] | None = None,
    ) -> str:
        """Write explanation of candidate's diff/notes/summaries; retries up to 2 rounds on failure."""
        entry: dict[str, Any] = {}
        if record is not None:
            record["explanation"] = entry
        error = ""
        for round_number in range(1, _EXPLANATION_ROUNDS + 1):
            entry["rounds"] = round_number
            name = _EXPLANATION_FILE if round_number == 1 else f"{_EXPLANATION_FILE}_round_{round_number}"
            try:
                messages = build_explanation_messages(
                    node_id=node_id,
                    derived_from_id=derived_from_id,
                    hypothesis=hypothesis,
                    surfaces=surfaces,
                    diff_text=diff_text,
                    notes=notes,
                    summaries=summaries,
                    max_item_chars=self.max_item_chars,
                    max_diff_chars=self.max_diff_chars,
                    max_skill_chars=self.max_skill_chars,
                )
                text = await self._call_until_read(
                    messages,
                    parse_explanation,
                    stage="explain",
                    name=name,
                    folder=folder,
                    entry=entry,
                )
            except BudgetExhausted:
                raise
            except Exception as exc:
                error = error_message(exc)
                continue
            entry.update({"status": "written", "text": text})
            return text
        entry.update({"status": "failed", "error": error})
        return ""

    async def _call_until_read(
        self,
        messages: list[dict[str, str]],
        parse: Callable[[str], str],
        *,
        stage: str,
        name: str,
        folder: Path | None,
        entry: dict[str, Any],
    ) -> str:
        self._write_json(folder, f"{name}_prompt.json", {"messages": messages})
        started = time.monotonic()
        try:
            for attempt in (1, 2):
                reply = await self.call(messages, stage=stage)
                reply_file = f"{name}_reply.txt" if attempt == 1 else f"{name}_reply_{attempt}.txt"
                self._write_text(folder, reply_file, reply)
                try:
                    return parse(reply)
                except ValueError:
                    entry["unreadable_replies"] = entry.get("unreadable_replies", 0) + 1
                    if attempt == 2:
                        raise
        finally:
            elapsed_ms = max(0, round((time.monotonic() - started) * 1000))
            entry["call_duration_ms"] = entry.get("call_duration_ms", 0) + elapsed_ms
        raise AssertionError("unreachable")

    @staticmethod
    def _write_json(folder: Path | None, filename: str, payload: dict[str, Any]) -> None:
        if folder is None:
            return
        try:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / filename).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError:
            return

    @staticmethod
    def _write_text(folder: Path | None, filename: str, text: str) -> None:
        if folder is None:
            return
        try:
            folder.mkdir(parents=True, exist_ok=True)
            body = text if text.endswith("\n") else f"{text}\n"
            (folder / filename).write_text(body, encoding="utf-8")
        except OSError:
            return
