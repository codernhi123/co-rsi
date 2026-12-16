# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SQLite research database (proposer.db) shared across Wallace RSI draws and research subagents."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from filelock import FileLock

from library.algorithms.wallace.search_tree import REASONS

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
    marker = f"\n...[{len(text) - limit:,} characters cut]...\n"
    room = max(0, limit - len(marker))
    head = (room * 2) // 3
    tail = room - head
    if tail <= 0:
        return text[:head] + marker
    tail_start = len(text) - tail
    return text[:head] + marker + text[tail_start:]


def _net_item_changes(edits: Sequence[Mapping[str, Any]]) -> list[tuple[str, str, str, list[str]]]:
    """Collapse a node's edit log into net per-(surface, name) changes."""
    by_item: dict[tuple[str, str], dict[str, Any]] = {}
    for edit in edits:
        surface = str(edit.get("surface") or "")
        name = str(edit.get("name") or "")
        op = str(edit.get("operation") or "")
        path = str(edit.get("path") or "")
        if not surface or not name or not op:
            continue
        if surface == "skill" and path and op == "remove":
            op = "modify"
        key = (surface, name)
        targets = [str(t) for t in (edit.get("target_task_ids") or ()) if str(t)]
        current = by_item.get(key)
        if current is None:
            by_item[key] = dict(operation=op, targets=list(dict.fromkeys(targets)))
            continue
        prev = current.get("operation")
        if prev == "add" and op == "remove":
            by_item.pop(key, None)
            continue
        if prev != "add":
            current["operation"] = op
        merged = list(dict.fromkeys([*current.get("targets", ()), *targets]))
        current["targets"] = merged
    rows = []
    for (surface, name), info in sorted(by_item.items()):
        rows.append((name, str(info.get("operation")), surface, list(info.get("targets") or ())))
    return rows


class TaskDatabase:
    """Five-table SQLite research database (WAL + FileLock) for Wallace RSI digests and tree history."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)
        self.db_file = self.path / "proposer.db"
        self._file_lock = FileLock(str(self.path / "proposer.db.lock"))
        self.lock = threading.Lock()
        with self._file_lock:
            self.conn = sqlite3.connect(str(self.db_file), check_same_thread=False, timeout=30.0)
            self.conn.execute("PRAGMA journal_mode = WAL;")
            self.conn.execute("PRAGMA foreign_keys = ON;")
            self._init_schema()
            rows = self.conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND sql IS NOT NULL ORDER BY rowid;"
            ).fetchall()
            self.layouts: str = "\n\n".join(str(row[0]) for row in rows)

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

    async def get_summary(self, node_id: str, task_id: str) -> str | None:
        return await asyncio.to_thread(self._read_digest, node_id, task_id, "digest_summary", "")

    def _read_digest(self, node_id: str, task_id: str, column: str, episode_id: str) -> str | None:
        with self.lock, self._file_lock:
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

    def _put_failed(self, node_id: str, task_id: str, digest: str, digest_summary: str) -> None:
        with self.lock, self._file_lock, self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO FailedEpisodeDigests VALUES (?, ?, ?, ?);",
                (task_id, node_id, digest, digest_summary),
            )

    def _put_passed(self, node_id: str, task_id: str, episode_id: str, digest: str, digest_summary: str) -> None:
        with self.lock, self._file_lock, self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO PassedEpisodeDigests VALUES (?, ?, ?, ?, ?);",
                (task_id, node_id, episode_id, digest, digest_summary),
            )

    async def update_summary(self, node_id: str, task_id: str, digest_summary: str, *, episode_id: str = "") -> None:
        await asyncio.to_thread(self._update_summary, node_id, task_id, digest_summary, episode_id)

    def _update_summary(self, node_id: str, task_id: str, digest_summary: str, episode_id: str) -> None:
        with self.lock, self._file_lock, self.conn:
            if episode_id:
                self.conn.execute(
                    "UPDATE PassedEpisodeDigests SET digest_summary = ? "
                    "WHERE taskID = ? AND nodeID = ? AND episodeID = ?;",
                    (digest_summary, task_id, node_id, episode_id),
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
        with self.lock, self._file_lock:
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
        with self.lock, self._file_lock:
            rows = self.conn.execute(
                "SELECT taskID, episodeID FROM PassedEpisodeDigests WHERE nodeID = ? ORDER BY taskID, episodeID;",
                (node_id,),
            ).fetchall()
        runs: dict[str, list[str]] = {}
        for task_id, episode_id in rows:
            runs.setdefault(str(task_id), []).append(str(episode_id))
        return runs

    async def sync_from_payload(self, payload: Mapping[str, Any]) -> None:
        """Atomically refill Nodes, Changes, and Counts from orchestrator's wallace_db_sync."""
        await asyncio.to_thread(self._sync_nodes, payload)

    def _sync_nodes(self, payload: Mapping[str, Any]) -> None:
        nodes_rows = []
        changes_rows = []
        counts_rows = []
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

            for name, op, surface, targets in _net_item_changes(entry.get("edits") or ()):
                changes_rows.append((node_id, name, op, surface, json.dumps(targets)))

            own_counts = entry.get("own_counts") or {}
            for task_id, counts in own_counts.items():
                ep = int(counts.get("episodes") or 0)
                if ep > 0:
                    counts_rows.append((str(task_id), node_id, int(counts.get("passes") or 0), ep))

        with self.lock, self._file_lock, self.conn:
            self.conn.execute("DELETE FROM Changes;")
            self.conn.execute("DELETE FROM Counts;")
            self.conn.execute("DELETE FROM Nodes;")
            self.conn.executemany("INSERT INTO Nodes VALUES (?, ?, ?, ?, ?, ?);", nodes_rows)
            self.conn.executemany("INSERT INTO Changes VALUES (?, ?, ?, ?, ?);", changes_rows)
            self.conn.executemany("INSERT INTO Counts VALUES (?, ?, ?, ?);", counts_rows)

    async def query(self, sql_cmd: str) -> str:
        """Run one read-only SQL statement for a research subagent."""
        return await asyncio.to_thread(self._sql_execute, sql_cmd)

    def _sql_execute(self, sql_cmd: str) -> str:
        uri = self.db_file.resolve().as_uri() + "?mode=ro"
        tmp_conn = sqlite3.connect(uri, uri=True)
        try:
            tmp_conn.execute("PRAGMA query_only = ON;")
            tmp_conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
            deadline = time.monotonic() + _QUERY_SECONDS

            def _expired() -> bool:
                return time.monotonic() >= deadline

            tmp_conn.set_progress_handler(_expired, 1000)
            cursor = tmp_conn.execute(sql_cmd)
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
            tmp_conn.close()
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

    async def overview(
        self, node_id: str, focus_task_ids: Sequence[str], ancestors: Sequence[str] = ()
    ) -> str:
        return await asyncio.to_thread(self._overview, node_id, list(focus_task_ids), list(ancestors))

    def _overview(self, node_id: str, focus_task_ids: list[str], ancestors: list[str]) -> str:
        lineage = {node_id, *ancestors}
        with self.lock, self._file_lock:
            total_nodes = int(self.conn.execute("SELECT COUNT(*) FROM Nodes;").fetchone()[0])
            live_nodes = int(self.conn.execute("SELECT COUNT(*) FROM Nodes WHERE status = 'live';").fetchone()[0])
            dead_nodes = total_nodes - live_nodes
            failed_total = int(self.conn.execute("SELECT COUNT(*) FROM FailedEpisodeDigests;").fetchone()[0])
            passed_total = int(self.conn.execute("SELECT COUNT(*) FROM PassedEpisodeDigests;").fetchone()[0])
            lines = [
                f"Tree totals: {total_nodes} placed nodes ({live_nodes} live, {dead_nodes} dead), "
                f"{failed_total} failed-episode digests, {passed_total} passed-episode digests."
            ]
            for task_id in focus_task_ids:
                other_counts = self.conn.execute(
                    "SELECT nodeID FROM Counts WHERE taskID = ?;", (task_id,)
                ).fetchall()
                outside_counts = sum(1 for (nid,) in other_counts if nid not in lineage)
                other_failed = int(
                    self.conn.execute(
                        "SELECT COUNT(*) FROM FailedEpisodeDigests WHERE taskID = ? AND nodeID != ?;",
                        (task_id, node_id),
                    ).fetchone()[0]
                )
                other_passed = int(
                    self.conn.execute(
                        "SELECT COUNT(*) FROM PassedEpisodeDigests WHERE taskID = ? AND nodeID != ?;",
                        (task_id, node_id),
                    ).fetchone()[0]
                )
                own_passed = int(
                    self.conn.execute(
                        "SELECT COUNT(*) FROM PassedEpisodeDigests WHERE taskID = ? AND nodeID = ?;",
                        (task_id, node_id),
                    ).fetchone()[0]
                )
                changes = self.conn.execute(
                    "SELECT DISTINCT c.nodeID FROM Changes c, json_each(c.targetTasks) j WHERE j.value = ?;",
                    (task_id,),
                ).fetchall()
                outside_changes = sum(1 for (nid,) in changes if nid not in lineage)
                lines.append(
                    f"- Focus task {task_id}: other nodes have {outside_counts} results, "
                    f"{other_failed} failed digests, {other_passed} passed digests, {outside_changes} targeted fixes; "
                    f"parent has {own_passed} passed-episode digest(s)."
                )
            parent_total_counts = int(
                self.conn.execute("SELECT COUNT(*) FROM Counts WHERE nodeID = ?;", (node_id,)).fetchone()[0]
            )
            focus_counts = 0
            for tid in focus_task_ids:
                row = self.conn.execute(
                    "SELECT 1 FROM Counts WHERE nodeID = ? AND taskID = ?;", (node_id, tid)
                ).fetchone()
                if row:
                    focus_counts += 1
            other_parent_counts = parent_total_counts - focus_counts
            lines.append(f"Parent ({node_id}) own results on non-focus tasks: {max(0, other_parent_counts)}.")
        return "\n".join(lines)

    async def surface_history(self, surfaces: Sequence[str], recent_nodes: int) -> str:
        return await asyncio.to_thread(self._surface_history, list(surfaces), recent_nodes)

    def _surface_history(self, surfaces: list[str], recent_nodes: int) -> str:
        with self.lock, self._file_lock:
            total_changes = int(self.conn.execute("SELECT COUNT(*) FROM Changes;").fetchone()[0])
            if total_changes == 0:
                return ""
            recent_rows = self.conn.execute(
                "SELECT nodeID FROM Nodes WHERE placed > 0 ORDER BY placed DESC LIMIT ?;",
                (recent_nodes,),
            ).fetchall()
            recent_ids = [row[0] for row in recent_rows]
            lines = [f"Changes across the tree (and in the last {len(recent_ids)} placed nodes):"]
            for surf in surfaces:
                total = int(
                    self.conn.execute("SELECT COUNT(*) FROM Changes WHERE surface = ?;", (surf,)).fetchone()[0]
                )
                if recent_ids:
                    placeholders = ",".join("?" for _ in recent_ids)
                    recent = int(
                        self.conn.execute(
                            f"SELECT COUNT(*) FROM Changes WHERE surface = ? AND nodeID IN ({placeholders});",
                            (surf, *recent_ids),
                        ).fetchone()[0]
                    )
                else:
                    recent = 0
                last_row = self.conn.execute(
                    "SELECT c.nodeID FROM Changes c JOIN Nodes n ON c.nodeID = n.nodeID "
                    "WHERE c.surface = ? ORDER BY n.placed DESC LIMIT 1;",
                    (surf,),
                ).fetchone()
                last_str = f"last changed by {last_row[0]}" if last_row else "never changed"
                lines.append(f"- {surf}: {total} total, {recent} recent ({last_str})")
        return "\n".join(lines)
