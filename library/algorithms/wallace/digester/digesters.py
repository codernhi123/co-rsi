# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DigesterSwarm: cleans episodes, requests JSON cuts via metered model, builds digests & summaries into proposer.db."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .assemble import Reply, ReplyError, build_digest, number_record, parse_reply
from .cleaner import CleanedRun, LogRules, Wrapper
from .database import TaskDatabase, clip_text
from .system_prompt import DIGEST_SUMMARY_PROMPT, DIGESTER_PROMPT, PASSED_DIGEST_SUMMARY_PROMPT

ChatCallable = Callable[[list[dict[str, str]]], Awaitable[str]]
logger = logging.getLogger(__name__)

_REPLY_REMINDER = "\n(The record ends here. Reply with the JSON object only, as OUTPUT says.)\n"
_SUMMARY_REMINDER = "\n(The digest ends here. Reply with the summary only, in at most {limit:,} characters.)\n"
_SUMMARY_TOO_LONG = (
    "That summary has {chars:,} characters; the limit is {limit:,}. Write it again, shorter: "
    "fold more steps into fewer words, keeping every turn, error and number."
)
_COPY = re.compile(r'`([^`\n]+)`|"([^"\n]+)"|\u201c([^\u201d\n]+)\u201d')
_ELLIPSIS = re.compile(r"\s*(?:\.\.\.|\u2026)\s*")
_STEP_ID = re.compile(r"\bS\d{3,}\b")
_TAG_STEP_ID = re.compile(r"(?:· |–)(S\d{3,})\b")
_PASSED_EPISODES = 2
_DEFAULT_MAX_INPUT_CHARS = 160_000


def _clip_digester_input(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    head = limit // 2
    tail = max(0, limit - head - 80)
    omitted = len(text) - head - tail
    marker = f"\n... ⟪{omitted:,} characters omitted from middle to fit digester prompt limit⟫ ...\n"
    return text[:head] + marker + (text[-tail:] if tail else "")


def check_digest_summary(summary: str, digest: str) -> tuple[list[str], list[str]]:
    """Return quoted copies missing from ``digest`` and step IDs cited that ``digest`` lacks."""
    copies = [ticked or straight or curly for ticked, straight, curly in _COPY.findall(summary)]
    missing = []
    for copy in copies:
        pieces = [piece for piece in _ELLIPSIS.split(copy.strip('"\u201c\u201d ')) if piece]
        if any(piece not in digest for piece in pieces):
            missing.append(copy)
    cited = set(_STEP_ID.findall(summary))
    present = set(_TAG_STEP_ID.findall(digest))
    unknown = sorted(cited - present)
    return missing, unknown


class DigesterSwarm:
    """Produces and caches failed + passed episode digests and summaries in ``TaskDatabase``."""

    def __init__(
        self,
        *,
        chat: ChatCallable,
        db_conn: TaskDatabase,
        log_dir: Path | None = None,
        wrapper: Wrapper | None = None,
        log_rules: Sequence[LogRules] = (),
        max_calls: int = 8,
        summary_chars: int = 5_000,
        max_input_chars: int = _DEFAULT_MAX_INPUT_CHARS,
    ) -> None:
        if max_calls < 1:
            raise ValueError("DigesterSwarm.max_calls must be at least 1")
        if summary_chars < 1:
            raise ValueError("DigesterSwarm.summary_chars must be at least 1")
        if max_input_chars < 200:
            raise ValueError("DigesterSwarm.max_input_chars must be at least 200")
        self.chat = chat
        self.db_conn = db_conn
        self.log_dir = log_dir
        self.wrapper = Wrapper() if wrapper is None else wrapper
        self.log_rules = tuple(log_rules)
        self.summary_chars = summary_chars
        self.max_input_chars = max_input_chars
        self._calls = asyncio.Semaphore(max_calls)
        self._digests: dict[tuple[str, str, str], str] = {}
        self._locks: dict[tuple[str, str, str], asyncio.Lock] = {}

    async def digest_episodes(
        self,
        *,
        node_id: str,
        failed_runs: Mapping[str, CleanedRun],
        passed_runs: Mapping[str, Sequence[tuple[str, CleanedRun]]] | None = None,
    ) -> dict[str, str]:
        """Digest one failed episode per task (returned) and up to 2 passed episodes per task (DB only)."""
        passed_runs = passed_runs or {}
        tasks_map: dict[str, asyncio.Task[str | None]] = {}
        passed_tasks: list[asyncio.Task[str | None]] = []
        async with asyncio.TaskGroup() as group:
            for task_id, cleaned in failed_runs.items():
                tasks_map[task_id] = group.create_task(self.digest_one(node_id, task_id, cleaned))
            for task_id, pairs in passed_runs.items():
                for episode_id, cleaned in list(pairs)[:_PASSED_EPISODES]:
                    passed_tasks.append(
                        group.create_task(self.digest_one(node_id, task_id, cleaned, passed_episode=episode_id))
                    )
        results: dict[str, str] = {}
        for task_id, job in tasks_map.items():
            value = job.result()
            if value is not None:
                results[task_id] = value
        return results

    async def digest_one(
        self,
        node_id: str,
        task_id: str,
        cleaned: CleanedRun,
        *,
        passed_episode: str = "",
    ) -> str | None:
        """Digest one episode once per (node_id, task_id, passed_episode), saving digest + summary to DB."""
        key = (node_id, task_id, passed_episode)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key in self._digests:
                return self._digests.get(key)
            existing = await self.db_conn.get(node_id, task_id, episode_id=passed_episode)
            if existing is not None:
                self._digests[key] = existing
                return existing
            record = await asyncio.to_thread(number_record, cleaned)
            prompt_body = _clip_digester_input(record.text, self.max_input_chars)
            messages = [
                {"role": "system", "content": DIGESTER_PROMPT},
                {"role": "user", "content": prompt_body + _REPLY_REMINDER},
            ]
            folder = self._folder(node_id, task_id, passed_episode)
            self._write_log_json(folder, "prompt.json", {"messages": messages})
            try:
                texts, reply = await self._cut_replies(messages)
                digest = await asyncio.to_thread(build_digest, record, reply)
            except Exception as exc:
                logger.warning(
                    "[DigesterSwarm] cut failed for node=%s task=%s episode=%s (%s: %s); falling back to raw clip",
                    node_id,
                    task_id,
                    passed_episode or "failed",
                    type(exc).__name__,
                    exc,
                )
                texts = [f"digester_error: {type(exc).__name__}: {exc}"]
                digest = clip_text(record.text, self.summary_chars)
            self._digests[key] = digest
            for num, text in enumerate(texts, start=1):
                fname = "reply.txt" if num == 1 else f"reply_{num}.txt"
                self._write_log_text(folder, fname, text)
            self._write_log_text(folder, "digest.txt", digest)
            fallback_summary = clip_text(digest, self.summary_chars)
            try:
                await self.db_conn.put(
                    node_id,
                    task_id,
                    digest,
                    digest_summary=fallback_summary,
                    digest_type="passed" if passed_episode else "failed",
                    episode_id=passed_episode,
                )
            except Exception as exc:
                logger.warning(
                    "[DigesterSwarm] db put failed for node=%s task=%s episode=%s (%s: %s)",
                    node_id,
                    task_id,
                    passed_episode or "failed",
                    type(exc).__name__,
                    exc,
                )
                return digest
            try:
                summary = await self._summarize(
                    digest, folder, passed=bool(passed_episode), harness_use=cleaned.harness_use
                )
            except Exception as exc:
                logger.warning(
                    "[DigesterSwarm] summary failed for node=%s task=%s episode=%s (%s: %s)",
                    node_id,
                    task_id,
                    passed_episode or "failed",
                    type(exc).__name__,
                    exc,
                )
                summary = fallback_summary
            try:
                await self.db_conn.update_summary(node_id, task_id, summary, episode_id=passed_episode)
            except Exception as exc:
                logger.warning(
                    "[DigesterSwarm] db update_summary failed for node=%s task=%s episode=%s (%s: %s)",
                    node_id,
                    task_id,
                    passed_episode or "failed",
                    type(exc).__name__,
                    exc,
                )
            return digest

    async def _cut_replies(self, messages: list[dict[str, str]]) -> tuple[list[str], Reply]:
        texts: list[str] = []
        for _ in (1, 2):
            reply_text = await self._limited_call(messages)
            texts.append(reply_text)
            try:
                parsed = await asyncio.to_thread(parse_reply, reply_text)
                return texts, parsed
            except ReplyError:
                continue
        return texts, Reply()

    async def _summarize(
        self,
        digest: str,
        folder: Path | None,
        *,
        passed: bool,
        harness_use: Sequence[str],
    ) -> str:
        facts = "".join(f"⟦Harness use⟧ {line}\n" for line in harness_use)
        if len(facts) > self.summary_chars // 2:
            facts = ""
        limit = self.summary_chars - len(facts)
        if len(digest) <= self.summary_chars:
            summary = digest
            self._write_log_text(folder, "digest_summary.txt", summary)
            return summary

        sys_prompt = PASSED_DIGEST_SUMMARY_PROMPT if passed else DIGEST_SUMMARY_PROMPT
        clipped_digest = _clip_digester_input(digest, self.max_input_chars)
        messages = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": clipped_digest + _SUMMARY_REMINDER.format(limit=limit)},
        ]
        self._write_log_json(folder, "digest_summary_prompt.json", {"messages": messages})
        texts: list[str] = []
        try:
            for _ in (1, 2):
                out = await self._limited_call(messages)
                texts.append(out)
                chars = len(out.strip())
                if chars <= limit:
                    break
                messages = [
                    *messages,
                    {"role": "assistant", "content": out},
                    {"role": "user", "content": _SUMMARY_TOO_LONG.format(chars=chars, limit=limit)},
                ]
        except Exception as exc:
            logging.getLogger(__name__).warning("[DigesterSwarm] summary call failed: %s", exc)
        if texts:
            summary = facts + clip_text(texts[-1].strip(), limit)
            check_digest_summary(texts[-1], digest)
        else:
            summary = clip_text(digest, self.summary_chars)
        for num, text in enumerate(texts, start=1):
            fname = "digest_summary_reply.txt" if num == 1 else f"digest_summary_reply_{num}.txt"
            self._write_log_text(folder, fname, text)
        self._write_log_text(folder, "digest_summary.txt", summary)
        return summary

    async def _limited_call(self, messages: list[dict[str, str]]) -> str:
        async with self._calls:
            return await self.chat(messages)

    def _folder(self, node_id: str, task_id: str, passed_episode: str) -> Path | None:
        if self.log_dir is None:
            return None
        base = self.log_dir / node_id / task_id
        return base / f"passed_{passed_episode}" if passed_episode else base

    @staticmethod
    def _write_log_json(folder: Path | None, name: str, payload: Any) -> None:
        if folder is None:
            return
        try:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        except OSError:
            return

    @staticmethod
    def _write_log_text(folder: Path | None, name: str, text: str) -> None:
        if folder is None:
            return
        try:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text, encoding="utf-8")
        except OSError:
            return
