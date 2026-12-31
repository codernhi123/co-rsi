# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DigesterSwarm: cleans episodes, requests JSON cuts via metered model, and builds digests into TaskDatabase."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from corsi.algorithm.wallace.proposer.model_bridge import error_message
from corsi.substrate.metering.llm_meter import BudgetExhausted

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
_SAFE_SEGMENT = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_segment(value: str) -> str:
    cleaned = _SAFE_SEGMENT.sub("_", str(value or "").strip()).strip(".")
    return cleaned or "item"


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
    ) -> None:
        if max_calls < 1:
            raise ValueError("DigesterSwarm.max_calls must be at least 1")
        if summary_chars < 1:
            raise ValueError("DigesterSwarm.summary_chars must be at least 1")
        self.chat = chat
        self.db_conn = db_conn
        self.log_dir = log_dir
        self.wrapper = Wrapper() if wrapper is None else wrapper
        self.log_rules = tuple(log_rules)
        self.summary_chars = summary_chars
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

        async def _safe_one(task_id: str, cleaned: CleanedRun, *, passed_episode: str = "") -> str | None:
            try:
                return await self.digest_one(node_id, task_id, cleaned, passed_episode=passed_episode)
            except BudgetExhausted:
                raise
            except Exception:
                return None

        try:
            async with asyncio.TaskGroup() as group:
                for task_id, cleaned in failed_runs.items():
                    tasks_map[task_id] = group.create_task(_safe_one(task_id, cleaned))
                for task_id, pairs in passed_runs.items():
                    for episode_id, cleaned in list(pairs)[:_PASSED_EPISODES]:
                        group.create_task(_safe_one(task_id, cleaned, passed_episode=episode_id))
        except BaseExceptionGroup as group:
            for sub in group.exceptions:
                if isinstance(sub, BudgetExhausted):
                    raise sub from group
            raise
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
    ) -> str:
        """Digest one episode once per (node_id, task_id, passed_episode), saving digest + summary to DB.

        Transient cut failures raise instead of poisoning the digest cache with clipped error fallbacks.
        """
        key = (node_id, task_id, passed_episode)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key in self._digests:
                return self._digests.get(key, "")
            existing = await self.db_conn.get(node_id, task_id, episode_id=passed_episode)
            if existing is not None:
                self._digests[key] = existing
                return existing
            record = await asyncio.to_thread(number_record, cleaned)
            folder = self._folder(node_id, task_id, passed_episode)
            needs_cut_call = record.count > 0 or any(step.role == "tool" for step in cleaned.steps)
            if needs_cut_call:
                messages = [
                    {"role": "system", "content": DIGESTER_PROMPT},
                    {"role": "user", "content": record.text + _REPLY_REMINDER},
                ]
                self._write_log_json(folder, "prompt.json", {"messages": messages})
                try:
                    texts, reply = await self._cut_replies(messages)
                except BudgetExhausted:
                    raise
                except Exception as exc:
                    logger.warning(
                        "[DigesterSwarm] cut failed for node=%s task=%s episode=%s (%s: %s); skipping DB write",
                        node_id,
                        task_id,
                        passed_episode or "failed",
                        type(exc).__name__,
                        error_message(exc),
                    )
                    raise
                digest = await asyncio.to_thread(build_digest, record, reply)
            else:
                texts = []
                digest = await asyncio.to_thread(build_digest, record, Reply())
            for num, text in enumerate(texts, start=1):
                fname = "reply.txt" if num == 1 else f"reply_{num}.txt"
                self._write_log_text(folder, fname, text)
            self._write_log_text(folder, "digest.txt", digest)
            try:
                summary = await self._summarize(
                    digest, folder, passed=bool(passed_episode), harness_use=cleaned.harness_use
                )
            except BudgetExhausted:
                raise
            except Exception as exc:
                logger.warning(
                    "[DigesterSwarm] summary failed for node=%s task=%s episode=%s (%s: %s); skipping DB write",
                    node_id,
                    task_id,
                    passed_episode or "failed",
                    type(exc).__name__,
                    error_message(exc),
                )
                raise
            try:
                await self.db_conn.put(
                    node_id,
                    task_id,
                    digest,
                    digest_summary=summary,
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
                    error_message(exc),
                )
                raise
            self._digests[key] = digest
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
        messages = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": digest + _SUMMARY_REMINDER.format(limit=limit)},
        ]
        self._write_log_json(folder, "digest_summary_prompt.json", {"messages": messages})
        texts: list[str] = []
        try:
            for _ in (1, 2):
                out = await self._limited_call(messages)
                stripped = out.strip()
                if not stripped:
                    messages = [
                        *messages,
                        {"role": "assistant", "content": out},
                        {"role": "user", "content": "Your reply was empty. Provide a concise non-empty summary."},
                    ]
                    continue
                texts.append(out)
                chars = len(stripped)
                if chars <= limit:
                    break
                messages = [
                    *messages,
                    {"role": "assistant", "content": out},
                    {"role": "user", "content": _SUMMARY_TOO_LONG.format(chars=chars, limit=limit)},
                ]
        except BudgetExhausted:
            raise
        except Exception as exc:
            logger.warning("[DigesterSwarm] summary call failed: %s", error_message(exc))
            if not texts:
                raise
        if not texts:
            raise RuntimeError("DigesterSwarm summary LLM returned empty text on every attempt")
        summary = facts + clip_text(texts[-1].strip(), limit)
        missing, unknown = check_digest_summary(texts[-1], digest)
        if missing or unknown:
            logger.warning(
                "[DigesterSwarm] summary check warnings: missing_copies=%d unknown_steps=%s",
                len(missing),
                unknown,
            )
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
        base = self.log_dir / _safe_segment(node_id) / _safe_segment(task_id)
        return base / f"passed_{_safe_segment(passed_episode)}" if passed_episode else base

    @staticmethod
    def _atomic_write(folder: Path | None, name: str, text: str) -> None:
        if folder is None:
            return
        tmp_path: str | None = None
        try:
            folder.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=f".{name}.", dir=str(folder))
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            os.replace(tmp_path, folder / name)
        except OSError:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    return

    @classmethod
    def _write_log_json(cls, folder: Path | None, name: str, payload: Any) -> None:
        cls._atomic_write(folder, name, json.dumps(payload, indent=2, ensure_ascii=False))

    @classmethod
    def _write_log_text(cls, folder: Path | None, name: str, text: str) -> None:
        cls._atomic_write(folder, name, text)
