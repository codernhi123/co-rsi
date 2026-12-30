# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SQLite research database (ephemeral ``:memory:`` or file-backed) for Wallace RSI draws and research subagents."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from filelock import FileLock

from corsi.algorithm.wallace.search_tree import REASONS

_QUERY_ROWS = 200
_CELL_CHARS = 200_000
_ANSWER_CHARS = 230_000
_QUERY_SECONDS = 10.0

_DEAD_REASONS = {reason: words for reason, words in REASONS.items() if reason.startswith("blank_root_gate_")}


def clip_text(text: str, limit: int) -> str:
    """Keep two thirds from start and one third from end when ``text`` exceeds ``limit``."""
    if len(text) <= limit:
        return text
    if limit < 40:
        return text[:limit]
    sample = f"\n...[{len(text):,} characters cut]...\n"
    room = limit - len(sample)
    if room <= 0:
        return text[:limit]
    head = (room * 2) // 3
    tail = room - head
    omitted = len(text) - head - tail
    marker = f"\n...[{omitted:,} characters cut]...\n"
    if tail <= 0:
        return text[:head] + marker
    tail_start = len(text) - tail
    return text[:head] + marker + text[tail_start:]


def _n(count: int, noun: str) -> str:
    """Return ``count`` and ``noun``, plural unless ``count`` is 1."""
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _net_item_changes(edits: Sequence[Mapping[str, Any]]) -> list[tuple[str, str, str, list[str]]]:
    """Collapse a node's edit log into net per-(surface, name) changes in first-touched order."""
    items: dict[tuple[str, str], dict[str, Any]] = {}
    for edit in edits:
        if not isinstance(edit, Mapping):
            continue
        surface = str(edit.get("surface") or "")
        name = str(edit.get("name") or "")
        if not surface or not name:
            continue
        operation = str(edit.get("operation") or "modify")
        path = str(edit.get("path") or "")
        is_skill_subfile_change = operation == "remove" or (operation == "add" and path != "SKILL.md")
        if surface == "skill" and path and is_skill_subfile_change:
            operation = "modify"
        key = (surface, name)
        entry = items.get(key)
        if entry is None:
            entry = {"first": operation, "last": operation, "targets": []}
            items[key] = entry
        entry["last"] = operation
        for task_id in edit.get("target_task_ids") or ():
            tid = str(task_id)
            if tid and tid not in entry["targets"]:
                entry["targets"].append(tid)
    rows: list[tuple[str, str, str, list[str]]] = []
    for (surface, name), entry in items.items():
        if entry["first"] == "add":
            if entry["last"] == "remove":
                continue
            net_op = "add"
        else:
            net_op = "remove" if entry["last"] == "remove" else "modify"
        rows.append((name, net_op, surface, list(entry["targets"])))
    return rows


class TaskDatabase:
    """Five-table SQLite research database for Wallace RSI digests and tree history.

    Supports both ephemeral in-memory instances (``TaskDatabase(":memory:")``) used by stateless
    ``wallace_digester`` and read-only ``wallace_agent_proposer`` calls, and file-backed instances
    that open cleanly on read-only directories (falling back to ``?mode=ro&immutable=1``).
    """

    def __init__(self, path: str | Path = ":memory:", *, read_only: bool = False) -> None:
        raw_str = str(path)
        self.in_memory = raw_str == ":memory:"
        if self.in_memory:
            self.path = Path(".")
            self.db_file = Path(":memory:")
            self.read_only = False
            self.lock = threading.Lock()
            self._file_lock: FileLock | None = None
            self.conn = sqlite3.connect(":memory:", check_same_thread=False)
            self.conn.execute("PRAGMA foreign_keys = ON;")
            self._init_schema()
            rows = self.conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND sql IS NOT NULL ORDER BY rowid;"
            ).fetchall()
            self.layouts: str = "\n\n".join(str(row[0]) for row in rows)
            if read_only:
                self.set_read_only()
            return

        raw_path = Path(path)
        if raw_path.suffix == ".db":
            self.db_file = raw_path
            self.path = raw_path.parent
        else:
            self.path = raw_path
            self.db_file = self.path / "proposer.db"
        self.read_only = read_only
        self.lock = threading.Lock()
        self._file_lock = None if read_only else FileLock(str(self.path / "proposer.db.lock"))
        if read_only:
            base_uri = self.db_file.resolve().as_uri()
            try:
                self.conn = sqlite3.connect(f"{base_uri}?mode=ro", uri=True, check_same_thread=False, timeout=30.0)
                self.conn.execute("PRAGMA query_only = ON;")
                rows = self.conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'table' AND sql IS NOT NULL ORDER BY rowid;"
                ).fetchall()
            except sqlite3.OperationalError:
                if hasattr(self, "conn"):
                    self.conn.close()
                self.conn = sqlite3.connect(
                    f"{base_uri}?mode=ro&immutable=1", uri=True, check_same_thread=False, timeout=30.0
                )
                self.conn.execute("PRAGMA query_only = ON;")
                rows = self.conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'table' AND sql IS NOT NULL ORDER BY rowid;"
                ).fetchall()
            self.layouts = "\n\n".join(str(row[0]) for row in rows)
            return

        self.path.mkdir(parents=True, exist_ok=True)
        with self._write_guard():
            self.conn = sqlite3.connect(str(self.db_file), check_same_thread=False, timeout=30.0)
            self.conn.execute("PRAGMA journal_mode = DELETE;")
            self.conn.execute("PRAGMA foreign_keys = ON;")
            self._init_schema()
            rows = self.conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND sql IS NOT NULL ORDER BY rowid;"
            ).fetchall()
            self.layouts = "\n\n".join(str(row[0]) for row in rows)

    def set_read_only(self) -> None:
        """Switch this connection to read-only query mode (used after loading an ephemeral DB)."""
        with self.lock:
            self.conn.execute("PRAGMA query_only = ON;")
            self.read_only = True

    def _write_guard(self):
        if self.read_only:
            raise sqlite3.OperationalError("TaskDatabase is open read-only")
        return contextlib.nullcontext() if self._file_lock is None else self._file_lock

    def _read_guard(self):
        return contextlib.nullcontext() if self._file_lock is None else self._file_lock

    def _init_schema(self) -> None:
        with self.conn:
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS FailedEpisodeDigests (
                    -- One row per node and task: the digest of the node's own first failed episode of the task.
                    taskID TEXT NOT NULL,
                    nodeID TEXT NOT NULL,
                    -- digest: exact-quote episode with cuts marked in ⟦ ⟧ and ⟪ ⟫. Use substr() if long.
                    digest TEXT NOT NULL,
                    -- digest_summary: <= 5,000 chars. Starts with ⟦Episode outcome⟧ (full digest) or ⟦Harness use⟧.
                    digest_summary TEXT NOT NULL,
                    CONSTRAINT PK_task_node PRIMARY KEY (taskID, nodeID)
                ) STRICT;
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS PassedEpisodeDigests (
                    -- Up to 2 passed episodes per node and task; compare side by side with FailedEpisodeDigests.
                    taskID TEXT NOT NULL,
                    nodeID TEXT NOT NULL,
                    episodeID TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    digest_summary TEXT NOT NULL,
                    CONSTRAINT PK_task_node_run PRIMARY KEY (taskID, nodeID, episodeID)
                ) STRICT;
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS Nodes (
                    -- One row per placed node in the tree; seed has placed = 0 and derivedFromNodeID = NULL.
                    nodeID TEXT PRIMARY KEY,
                    derivedFromNodeID TEXT,
                    status TEXT NOT NULL,
                    hypothesis TEXT,
                    explanation TEXT,
                    placed INT NOT NULL
                ) STRICT;
                """
            )
            self.conn.execute("CREATE INDEX IF NOT EXISTS NodesByPlacement ON Nodes (placed);")
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS Changes (
                    -- One row per harness item a node's change touched; targetTasks is a JSON list.
                    nodeID TEXT NOT NULL,
                    name TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    surface TEXT NOT NULL,
                    targetTasks TEXT CHECK(json_valid(targetTasks)) NOT NULL,
                    FOREIGN KEY (nodeID) REFERENCES Nodes (nodeID)
                ) STRICT;
                """
            )
            self.conn.execute("CREATE INDEX IF NOT EXISTS ChangesByNode ON Changes (nodeID);")
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS Counts (
                    -- Only counts measured by the node itself (inherited triage counts are omitted).
                    taskID TEXT NOT NULL,
                    nodeID TEXT NOT NULL,
                    passCount INT NOT NULL,
                    episodeCount INT NOT NULL,
                    FOREIGN KEY (nodeID) REFERENCES Nodes (nodeID),
                    CONSTRAINT PK_task_node PRIMARY KEY (taskID, nodeID)
                ) STRICT;
                """
            )

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    async def get(self, node_id: str, task_id: str, *, episode_id: str = "") -> str | None:
        return await asyncio.to_thread(self._read_digest, node_id, task_id, "digest", episode_id)

    async def get_summary(self, node_id: str, task_id: str, passed_episode: str = "") -> str | None:
        return await asyncio.to_thread(self._read_digest, node_id, task_id, "digest_summary", passed_episode)

    def _read_digest(self, node_id: str, task_id: str, column: str, episode_id: str) -> str | None:
        with self.lock, self._read_guard():
            if episode_id:
                row = self.conn.execute(
                    f"SELECT {column} FROM PassedEpisodeDigests WHERE taskID = ? AND nodeID = ? AND episodeID = ?;",
                    (task_id, node_id, episode_id),
                ).fetchone()
            else:
                row = self.conn.execute(
                    f"SELECT {column} FROM FailedEpisodeDigests WHERE taskID = ? AND nodeID = ?;",
                    (task_id, node_id),
                ).fetchone()
        return None if row is None else str(row[0])

    async def put(
        self,
        node_id: str,
        task_id: str,
        digest: str,
        *,
        digest_summary: str,
        digest_type: str = "failed",
        episode_id: str = "",
    ) -> None:
        if digest_type == "failed":
            await asyncio.to_thread(self._put_failed, node_id, task_id, digest, digest_summary)
        elif digest_type == "passed" and episode_id:
            await asyncio.to_thread(self._put_passed, node_id, task_id, episode_id, digest, digest_summary)
        else:
            raise ValueError(
                f"digest_type is 'failed', or 'passed' with an episode_id: got {digest_type!r} and {episode_id!r}"
            )

    def load_digests(self, digests: Sequence[Mapping[str, Any]]) -> None:
        """Bulk-insert archived digest rows into FailedEpisodeDigests / PassedEpisodeDigests."""
        failed_rows: list[tuple[str, str, str, str]] = []
        passed_rows: list[tuple[str, str, str, str, str]] = []
        for row in digests:
            if not isinstance(row, Mapping):
                continue
            node_id = str(row.get("node_id") or "")
            task_id = str(row.get("task_id") or "")
            passed_episode = str(row.get("passed_episode") or "")
            digest = str(row.get("digest") or "")
            summary = str(row.get("digest_summary") or digest)
            if not node_id or not task_id or not digest:
                continue
            if passed_episode:
                passed_rows.append((task_id, node_id, passed_episode, digest, summary))
            else:
                failed_rows.append((task_id, node_id, digest, summary))
        with self.lock, self._write_guard(), self.conn:
            if failed_rows:
                self.conn.executemany(
                    "INSERT OR IGNORE INTO FailedEpisodeDigests VALUES (?, ?, ?, ?);",
                    failed_rows,
                )
            if passed_rows:
                self.conn.executemany(
                    "INSERT OR IGNORE INTO PassedEpisodeDigests VALUES (?, ?, ?, ?, ?);",
                    passed_rows,
                )

    def _put_failed(self, node_id: str, task_id: str, digest: str, digest_summary: str) -> None:
        with self.lock, self._write_guard(), self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO FailedEpisodeDigests VALUES (?, ?, ?, ?);",
                (task_id, node_id, digest, digest_summary),
            )

    def _put_passed(self, node_id: str, task_id: str, episode_id: str, digest: str, digest_summary: str) -> None:
        with self.lock, self._write_guard(), self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO PassedEpisodeDigests VALUES (?, ?, ?, ?, ?);",
                (task_id, node_id, episode_id, digest, digest_summary),
            )

    async def update_summary(
        self,
        node_id: str,
        task_id: str,
        digest_summary: str,
        *,
        episode_id: str = "",
        expected_digest: str | None = None,
    ) -> None:
        await asyncio.to_thread(self._update_summary, node_id, task_id, digest_summary, episode_id, expected_digest)

    def _update_summary(
        self,
        node_id: str,
        task_id: str,
        digest_summary: str,
        episode_id: str,
        expected_digest: str | None = None,
    ) -> None:
        with self.lock, self._write_guard(), self.conn:
            if episode_id:
                if expected_digest is not None:
                    self.conn.execute(
                        "UPDATE PassedEpisodeDigests SET digest_summary = ? "
                        "WHERE taskID = ? AND nodeID = ? AND episodeID = ? AND digest = ?;",
                        (digest_summary, task_id, node_id, episode_id, expected_digest),
                    )
                else:
                    self.conn.execute(
                        "UPDATE PassedEpisodeDigests SET digest_summary = ? "
                        "WHERE taskID = ? AND nodeID = ? AND episodeID = ?;",
                        (digest_summary, task_id, node_id, episode_id),
                    )
            elif expected_digest is not None:
                self.conn.execute(
                    "UPDATE FailedEpisodeDigests SET digest_summary = ? "
                    "WHERE taskID = ? AND nodeID = ? AND digest = ?;",
                    (digest_summary, task_id, node_id, expected_digest),
                )
            else:
                self.conn.execute(
                    "UPDATE FailedEpisodeDigests SET digest_summary = ? WHERE taskID = ? AND nodeID = ?;",
                    (digest_summary, task_id, node_id),
                )

    async def passed_episodes(self, node_id: str) -> dict[str, list[str]]:
        return await asyncio.to_thread(self._passed_episodes, node_id)

    async def has_any_digest(self, node_id: str, task_id: str) -> bool:
        """Return True if either a failed or passed digest exists for (node_id, task_id)."""
        return await asyncio.to_thread(self._has_any_digest, node_id, task_id)

    def _has_any_digest(self, node_id: str, task_id: str) -> bool:
        with self.lock, self._read_guard():
            row = self.conn.execute(
                "SELECT 1 FROM FailedEpisodeDigests WHERE taskID = ? AND nodeID = ? LIMIT 1;",
                (task_id, node_id),
            ).fetchone()
            if row is not None:
                return True
            row = self.conn.execute(
                "SELECT 1 FROM PassedEpisodeDigests WHERE taskID = ? AND nodeID = ? LIMIT 1;",
                (task_id, node_id),
            ).fetchone()
            return row is not None

    def _passed_episodes(self, node_id: str) -> dict[str, list[str]]:
        with self.lock, self._read_guard():
            rows = self.conn.execute(
                "SELECT taskID, episodeID FROM PassedEpisodeDigests WHERE nodeID = ? ORDER BY taskID, episodeID;",
                (node_id,),
            ).fetchall()
        runs: dict[str, list[str]] = {}
        for task_id, episode_id in rows:
            runs.setdefault(str(task_id), []).append(str(episode_id))
        return runs

    async def sync_from_payload(self, payload: Mapping[str, Any]) -> None:
        """Monotonically upsert Nodes, Changes, and Counts from orchestrator tree state."""
        await asyncio.to_thread(self._sync_nodes, payload)

    def _sync_nodes(self, payload: Mapping[str, Any]) -> None:
        nodes_rows: list[tuple[Any, ...]] = []
        changes_by_node: dict[str, list[tuple[Any, ...]]] = {}
        counts_rows: list[tuple[Any, ...]] = []
        for entry in payload.get("nodes") or ():
            node_id = str(entry.get("node_id") or "")
            if not node_id:
                continue
            derived = entry.get("derived_from")
            derived_val = None if not derived else str(derived)
            if entry.get("dead"):
                reason = str(entry.get("reason") or "")
                human = _DEAD_REASONS.get(reason, reason or "failed gate")
                status = f"dead: {human}"
            else:
                status = "live"
            hyp = str(entry.get("hypothesis") or "").strip() or None
            exp = str(entry.get("explanation") or "").strip() or None
            placed = int(entry.get("placed") or 0)
            nodes_rows.append((node_id, derived_val, status, hyp, exp, placed))

            if derived_val is not None:
                changes_by_node[node_id] = [
                    (node_id, name, op, surface, json.dumps(targets))
                    for name, op, surface, targets in _net_item_changes(entry.get("edits") or ())
                ]

            own_counts = entry.get("own_counts") or {}
            for task_id, counts in own_counts.items():
                ep = int(counts.get("episodes") or 0)
                if ep > 0:
                    counts_rows.append((str(task_id), node_id, int(counts.get("passes") or 0), ep))

        with self.lock, self._write_guard(), self.conn:
            self.conn.executemany(
                """
                INSERT INTO Nodes (nodeID, derivedFromNodeID, status, hypothesis, explanation, placed)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(nodeID) DO UPDATE SET
                    derivedFromNodeID = excluded.derivedFromNodeID,
                    status = excluded.status,
                    hypothesis = excluded.hypothesis,
                    explanation = excluded.explanation,
                    placed = excluded.placed;
                """,
                nodes_rows,
            )
            for node_id, node_changes in changes_by_node.items():
                self.conn.execute("DELETE FROM Changes WHERE nodeID = ?;", (node_id,))
                if node_changes:
                    self.conn.executemany("INSERT INTO Changes VALUES (?, ?, ?, ?, ?);", node_changes)
            self.conn.executemany(
                """
                INSERT INTO Counts (taskID, nodeID, passCount, episodeCount)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(taskID, nodeID) DO UPDATE SET
                    passCount = excluded.passCount,
                    episodeCount = excluded.episodeCount;
                """,
                counts_rows,
            )

    async def query(self, sql_cmd: str) -> str:
        """Run one read-only SQL statement for a research subagent."""
        return await asyncio.to_thread(self._sql_execute, sql_cmd)

    @staticmethod
    def _readonly_authorizer(action: int, arg1: Any, arg2: Any, db_name: Any, trigger: Any) -> int:
        _ = (arg1, arg2, db_name, trigger)
        allowed = (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION)
        recursive = getattr(sqlite3, "SQLITE_RECURSIVE", None)
        if action in allowed or (recursive is not None and action == recursive):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    @staticmethod
    def _is_readonly_open_error(exc: sqlite3.OperationalError) -> bool:
        msg = str(exc).lower()
        return any(hint in msg for hint in ("readonly", "read-only", "unable to open", "disk i/o error"))

    def _sql_execute(self, sql_cmd: str) -> str:
        deadline = time.monotonic() + _QUERY_SECONDS

        def _expired() -> bool:
            return time.monotonic() >= deadline

        if self.in_memory:
            with self.lock:
                self.conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
                self.conn.set_progress_handler(_expired, 1000)
                try:
                    self.conn.execute("PRAGMA query_only = ON;")
                    self.conn.set_authorizer(self._readonly_authorizer)
                    cursor = self.conn.execute(sql_cmd)
                    columns = [col[0] for col in (cursor.description or ())]
                    rows = cursor.fetchmany(_QUERY_ROWS)
                    total = len(rows) + sum(1 for _ in cursor)
                except sqlite3.Error as exc:
                    if getattr(exc, "sqlite_errorname", None) == "SQLITE_INTERRUPT":
                        return (
                            f"Stopped after {_QUERY_SECONDS:g} seconds: make the query smaller, "
                            "for example with LIMIT or a narrower WHERE."
                        )
                    return f"SQLite error occurred: {exc}"
                finally:
                    self.conn.set_authorizer(None)
                    self.conn.set_progress_handler(None, 0)
                    if not self.read_only:
                        self.conn.execute("PRAGMA query_only = OFF;")
        else:
            base_uri = self.db_file.resolve().as_uri()

            def _run_file_query(uri: str) -> tuple[list[str], list[tuple[Any, ...]], int]:
                tmp_conn = sqlite3.connect(uri, uri=True, timeout=30.0)
                try:
                    tmp_conn.execute("PRAGMA query_only = ON;")
                    tmp_conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
                    tmp_conn.set_authorizer(self._readonly_authorizer)
                    tmp_conn.set_progress_handler(_expired, 1000)
                    cursor = tmp_conn.execute(sql_cmd)
                    cols = [col[0] for col in (cursor.description or ())]
                    fetched = cursor.fetchmany(_QUERY_ROWS)
                    count = len(fetched) + sum(1 for _ in cursor)
                    return cols, fetched, count
                finally:
                    tmp_conn.set_authorizer(None)
                    tmp_conn.close()

            try:
                try:
                    columns, rows, total = _run_file_query(f"{base_uri}?mode=ro")
                except sqlite3.OperationalError as exc:
                    if not self._is_readonly_open_error(exc):
                        raise
                    columns, rows, total = _run_file_query(f"{base_uri}?mode=ro&immutable=1")
            except sqlite3.Error as exc:
                if getattr(exc, "sqlite_errorname", None) == "SQLITE_INTERRUPT":
                    return (
                        f"Stopped after {_QUERY_SECONDS:g} seconds: make the query smaller, "
                        "for example with LIMIT or a narrower WHERE."
                    )
                return f"SQLite error occurred: {exc}"
        lines = [f"showing {len(rows)} of {total} rows"]
        for number, row in enumerate(rows, start=1):
            lines.append(f"row {number}")
            for name, value in zip(columns, row, strict=True):
                text = "NULL" if value is None else clip_text(str(value), _CELL_CHARS)
                if "\n" in text:
                    lines.append(f"  {name}:")
                    lines.extend(f"    {part}" for part in text.split("\n"))
                else:
                    lines.append(f"  {name}: {text}")
        answer = "\n".join(lines)
        if len(answer) > _ANSWER_CHARS:
            note = f"\n...[the answer is cut at {_ANSWER_CHARS:,} characters: ask for fewer rows or columns]"
            cut_at = _ANSWER_CHARS - len(note)
            answer = answer[:cut_at] + note
        return answer

    async def overview(self, node_id: str, focus_task_ids: Sequence[str], ancestors: Sequence[str] = ()) -> str:
        return await asyncio.to_thread(self._overview, node_id, tuple(focus_task_ids), tuple(ancestors))

    def _overview(self, node_id: str, task_ids: tuple[str, ...], ancestors: tuple[str, ...]) -> str:
        lineage = json.dumps([node_id, *ancestors])
        with self.lock, self._read_guard():
            (explained,) = self.conn.execute("SELECT count(explanation) FROM Nodes;").fetchone()
            items, changers = self.conn.execute("SELECT count(*), count(DISTINCT nodeID) FROM Changes;").fetchone()
            digests, digested = self.conn.execute(
                "SELECT count(*), count(DISTINCT nodeID) FROM FailedEpisodeDigests;"
            ).fetchone()
            passes, passers = self.conn.execute(
                "SELECT count(*), count(DISTINCT nodeID) FROM PassedEpisodeDigests;"
            ).fetchone()
            lines = [
                f"- The tree: {_n(changers, 'node')} made {_n(items, 'change')} to harness items in all, and "
                f"{explained} wrote an explanation; {_n(digests, 'digest')} of failed episodes of "
                f"{_n(digested, 'node')}, and {passes} of passed episodes of {_n(passers, 'node')}."
            ]
            for task_id in task_ids:
                results, every, some = self.conn.execute(
                    "SELECT count(*), count(*) FILTER (WHERE passCount = episodeCount), "
                    "count(*) FILTER (WHERE passCount > 0 AND passCount < episodeCount) "
                    "FROM Counts WHERE taskID = ? AND nodeID NOT IN (SELECT value FROM json_each(?));",
                    (task_id, lineage),
                ).fetchone()
                (digest_nodes,) = self.conn.execute(
                    "SELECT count(*) FROM FailedEpisodeDigests WHERE taskID = ? AND nodeID != ?;",
                    (task_id, node_id),
                ).fetchone()
                (aiming_nodes,) = self.conn.execute(
                    "SELECT count(DISTINCT nodeID) FROM Changes, json_each(targetTasks) "
                    "WHERE json_each.value = ? AND nodeID NOT IN (SELECT value FROM json_each(?));",
                    (task_id, lineage),
                ).fetchone()
                passed_nodes, own_passed = self.conn.execute(
                    "SELECT count(DISTINCT nodeID) FILTER (WHERE nodeID != ?1), count(*) FILTER (WHERE nodeID = ?1) "
                    "FROM PassedEpisodeDigests WHERE taskID = ?2;",
                    (node_id, task_id),
                ).fetchone()
                if any((results, digest_nodes, passed_nodes, aiming_nodes)):
                    line = (
                        f"- Focus task {task_id}: {_n(results, 'node')} outside the lineage tested it ({every} "
                        f"passed every episode, {some} some episodes, {results - every - some} none); "
                        f"{_n(digest_nodes, 'other node')} with a digest of a failed episode of it, and {passed_nodes} "
                        f"with a digest of a passed episode; {_n(aiming_nodes, 'node')} outside the lineage aimed a "
                        "change at it."
                    )
                else:
                    line = (
                        f"- Focus task {task_id}: no node outside the lineage has its own result on it or a change "
                        "aimed at it, and no other node has a digest of it."
                    )
                if own_passed:
                    line += (
                        f" The parent's own passed episodes of it: {_n(own_passed, 'digest')} in the database, "
                        "which you have not read."
                    )
                lines.append(line)
            own = self.conn.execute("SELECT taskID, passCount = episodeCount FROM Counts WHERE nodeID = ?;", (node_id,))
            passed = [every_run for task_id, every_run in own.fetchall() if task_id not in task_ids]
            own_digests = self.conn.execute(
                "SELECT taskID FROM FailedEpisodeDigests WHERE nodeID = ?;", (node_id,)
            ).fetchall()
        other_digests = sum(task_id not in task_ids for (task_id,) in own_digests)
        lines.append(
            f"- The parent (node {node_id}): its own results on {_n(len(passed), 'other task')} ({sum(passed)} passed "
            f"every episode), and its digests of failed episodes of {_n(other_digests, 'other task')}."
        )
        lines.append(
            "The lineage is the parent and the nodes above it: the lineage blocks show you their results on the focus "
            "tasks and their changes, so the counts of results and changes leave them out; the digest counts include "
            "the digests of the nodes above it, which you do not have. All of it is as of when this block was written: "
            "other draws can add nodes, changes, results and digests while you work."
        )
        return "\n".join(lines)

    async def surface_history(self, surfaces: Sequence[str], last_nodes: int) -> str:
        return await asyncio.to_thread(self._surface_history, tuple(surfaces), last_nodes)

    def _surface_history(self, surfaces: tuple[str, ...], last_nodes: int) -> str:
        with self.lock, self._read_guard():
            (total,) = self.conn.execute("SELECT count(*) FROM Nodes WHERE derivedFromNodeID IS NOT NULL;").fetchone()
            if not total:
                return "The tree holds only the seed, which changed nothing: no other node has been placed yet."
            recent_rows = self.conn.execute(
                "SELECT nodeID FROM Nodes WHERE derivedFromNodeID IS NOT NULL "
                "ORDER BY placed DESC, nodeID DESC LIMIT ?;",
                (last_nodes,),
            )
            recent = [node_id for (node_id,) in recent_rows]
            lines = [f"The tree has {_n(total, 'node')} besides the seed. By surface:"]
            lines.extend(self._surface_lines(surfaces))
            lines.append(f"The last {_n(len(recent), 'node')} placed, by surface:")
            among_recent = "WHERE nodeID IN (SELECT value FROM json_each(?))"
            lines.extend(self._surface_lines(surfaces, among_recent, json.dumps(recent)))
        lines.append(
            "All of it is as of when this block was written: other draws can place nodes while you work. A node still "
            "being written or tested is not in it."
        )
        return "\n".join(lines)

    def _surface_lines(self, surfaces: tuple[str, ...], where: str = "", *params: object) -> list[str]:
        rows = self.conn.execute(
            f"SELECT surface, count(*), max(placed) FROM Changes JOIN Nodes USING (nodeID) {where} GROUP BY surface;",
            params,
        )
        counted = {surface: (items, last) for surface, items, last in rows}
        lines: list[str] = []
        for surface in surfaces:
            items, last = counted.get(surface, (0, None))
            line = f"- {surface}: {_n(items, 'item change')}"
            if items:
                (last_id,) = self.conn.execute(
                    "SELECT n.nodeID FROM Nodes AS n JOIN Changes AS c USING (nodeID) "
                    "WHERE c.surface = ? AND n.placed = ? ORDER BY n.nodeID DESC LIMIT 1;",
                    (surface, last),
                ).fetchone()
                (since,) = self.conn.execute("SELECT count(*) FROM Nodes WHERE placed > ?;", (last,)).fetchone()
                line += f"; last changed by node {last_id}, with {_n(since, 'node')} placed after it"
            lines.append(line)
        return lines
