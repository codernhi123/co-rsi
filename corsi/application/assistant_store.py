# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""User-scoped conversation history. Also bundled standalone in the desktop plugin."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from corsi.contracts.assistant import ActionProposal, AssistantThread, ConversationEvent


_SCHEMA = """
CREATE TABLE IF NOT EXISTS assistant_threads (
    thread_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    workspace_root TEXT NOT NULL,
    owner TEXT NOT NULL,
    title TEXT NOT NULL,
    active_harness_id TEXT NOT NULL,
    model_connection_id TEXT,
    bound_experiment_id TEXT,
    latest_run_dir TEXT,
    status TEXT NOT NULL CHECK(status IN ('idle','running_turn','error')),
    last_seq INTEGER NOT NULL DEFAULT 0,
    message_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS assistant_recent
    ON assistant_threads(owner, workspace_root, updated_at DESC);
CREATE INDEX IF NOT EXISTS assistant_by_experiment
    ON assistant_threads(owner, workspace_root, bound_experiment_id, updated_at DESC);
CREATE TABLE IF NOT EXISTS assistant_bindings (
    thread_id TEXT PRIMARY KEY REFERENCES assistant_threads(thread_id) ON DELETE CASCADE,
    experiment_uid TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS assistant_events (
    thread_id TEXT NOT NULL REFERENCES assistant_threads(thread_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (thread_id, seq)
);
CREATE TABLE IF NOT EXISTS action_proposals (
    proposal_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES assistant_threads(thread_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('run_start','run_resume','run_stop')),
    experiment_id TEXT NOT NULL,
    config_sha256 TEXT NOT NULL,
    binding_sha256 TEXT NOT NULL,
    plan_summary TEXT NOT NULL,
    requires_host_auth_ack INTEGER NOT NULL,
    host_auth_ack_checked INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK(status IN ('pending','executing','executed','failed','rejected','superseded')),
    result_run_dir TEXT,
    failure_reason TEXT,
    created_at REAL NOT NULL,
    resolved_at REAL,
    UNIQUE(thread_id, seq)
);
CREATE UNIQUE INDEX IF NOT EXISTS proposal_active ON action_proposals(thread_id)
    WHERE status IN ('pending','executing');
"""

_THREAD_FIELDS = """
thread_id, project_id, workspace_root, title, active_harness_id, model_connection_id,
bound_experiment_id, latest_run_dir, status, last_seq, created_at, updated_at,
(SELECT experiment_uid FROM assistant_bindings b WHERE b.thread_id=assistant_threads.thread_id) AS experiment_uid
"""


def corsi_home(*, create=True) -> Path:
    """Resolve once per operation so changing the launch directory cannot move history."""
    override = (os.environ.get("CORSI_HOME") or "").strip()
    home = Path(override).expanduser() if override else Path.home() / ".corsi"
    if not home.is_absolute():
        raise ValueError("CORSI_HOME 必须是绝对路径")
    if create:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
    return home.resolve()


def project_id(root: Path) -> str:
    return hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:24]


def official_workspace() -> Path:
    return corsi_home(create=False) / "workspaces/official"


def legacy_host_archive(root: Path) -> Path:
    """Return the legacy ~/.corsi/runs/.hosts/<project_id> path for read-only lookup."""
    parent = corsi_home(create=False) / "runs" / ".hosts" / project_id(root)
    if parent.is_symlink() or parent.resolve() != parent:
        raise ValueError("实验归档目录不能为符号链接")
    return parent


def frontend_archive(root: Path) -> Path:
    """Return the default Lab archive (~/.corsi/runs) or legacy host archive path."""
    if root == official_workspace():
        parent = corsi_home(create=False) / "runs"
        if parent.resolve() != parent:
            raise ValueError("实验归档目录不能为符号链接")
        return parent
    return legacy_host_archive(root)


def run_parent(root: Path) -> Path:
    """Store official runs under ~/.corsi/runs and local project runs under <project>/local_runs."""
    if root == official_workspace():
        return frontend_archive(root)
    return root / "local_runs"


def run_directory(root: Path, name: str) -> Path:
    resolved_root = root.resolve()
    parent = run_parent(resolved_root)
    if Path(name).is_absolute() or any(part.startswith(".") or part == ".." for part in Path(name).parts):
        raise ValueError("实验归档路径无效")
    path = parent / name
    if not path.exists():
        if resolved_root == official_workspace():
            legacy = resolved_root / "local_runs" / name
            if legacy.is_dir() and not legacy.is_symlink():
                path = legacy
        else:
            legacy = legacy_host_archive(resolved_root) / name
            if legacy.is_dir() and not legacy.is_symlink():
                path = legacy
    if path.is_symlink() or path.resolve() != path.parent.resolve() / path.name:
        raise ValueError("实验归档路径无效")
    return path


def _append(db, thread_id, seq, kind, turn, payload, now):
    db.execute(
        "INSERT INTO assistant_events(thread_id,seq,kind,turn_id,payload,created_at) VALUES(?,?,?,?,?,?)",
        (thread_id, seq, kind, turn, json.dumps(payload, ensure_ascii=False), now),
    )


class UnknownThread(ValueError):
    """The supplied workspace and identity have no matching thread."""


class AssistantStore:
    """Scope every lookup to the authenticated host identity and canonical workspace."""

    def __init__(self, root: Path, owner: str = "standalone"):
        self.root = str(root.resolve())
        self.project = project_id(root)
        self.owner = owner
        self.path = corsi_home() / "assistant.sqlite"
        if self.path.is_symlink():
            raise ValueError("会话数据库不能为符号链接")
        if not self.path.exists():
            self.path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)

    @contextmanager
    def _transaction(self, *, write=False):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db

    def _thread(self, db, thread_id):
        row = db.execute(
            "SELECT * FROM assistant_threads WHERE thread_id=? AND workspace_root=? AND owner=?",
            (thread_id, self.root, self.owner),
        ).fetchone()
        if row is None:
            raise UnknownThread("找不到这条对话")
        return row

    def run_directory(self, name):
        return run_directory(Path(self.root), name)

    def threads(self, *, all_projects=False, experiment=None) -> list[AssistantThread]:
        with self._transaction() as db:
            rows = db.execute(
                f"SELECT {_THREAD_FIELDS} FROM assistant_threads WHERE (workspace_root=? OR ?) AND owner=? "
                "AND (? IS NULL OR (bound_experiment_id=? AND latest_run_dir IS NOT NULL)) "
                "ORDER BY updated_at DESC, thread_id",
                (self.root, all_projects, self.owner, experiment, experiment),
            )
            # Older drafts recorded a proposed name before an experiment existed.
            return [
                dict(row, bound_experiment_id=row["bound_experiment_id"] if row["latest_run_dir"] else None)
                for row in rows
            ]

    def events(self, thread_id: str, after_seq: int = 0) -> list[ConversationEvent]:
        if not 0 <= after_seq < 2**63:
            raise ValueError("无效的会话游标")
        with self._transaction() as db:
            self._thread(db, thread_id)
            rows = db.execute(
                "SELECT * FROM assistant_events WHERE thread_id=? AND seq>? ORDER BY seq",
                (thread_id, after_seq),
            )
            return [dict(row, payload=json.loads(row["payload"])) for row in rows]

    def append_progress(self, thread_id, revision, previous, current):
        """Persist sanitized text deltas. Tool boundaries can reset the visible answer."""
        changes = []
        for field in ("text", "reasoning"):
            before = previous.get(field, "")
            after = current.get(field, "")
            if before == after:
                continue
            offset = len(before) if after.startswith(before) else 0
            changes.append(("assistant_message", {"field": field, "delta": after[offset:], "offset": offset}))
        if previous.get("steps") != current.get("steps"):
            changes.append(("tool_step", {"steps": current["steps"]}))
        if not changes:
            return
        with self._transaction(write=True) as db:
            thread = self._thread(db, thread_id)
            if thread["status"] != "running_turn":
                return
            now = time.time()
            seq = thread["last_seq"]
            for kind, payload in changes:
                seq += 1
                _append(db, thread_id, seq, kind, str(revision), payload, now)
            db.execute(
                "UPDATE assistant_threads SET last_seq=?, updated_at=? WHERE thread_id=?",
                (seq, now, thread_id),
            )

    def save_turn(self, state):
        """Append only unseen messages. Retrying the same local receipt is idempotent."""
        messages = state.get("history") or []
        if not messages:
            return
        thread_id = state["id"]
        title = " ".join(messages[0]["text"].split())[:64] or "新对话"
        status = {"planning": "running_turn", "failed": "error"}.get(state["status"], "idle")
        harness = state.get("planner_runtime") or (state.get("form") or {}).get("origin") or "workswarm"
        run = state.get("run_name")
        run_dir = str(self.run_directory(run)) if run else None
        with self._transaction(write=True) as db:
            now = time.time()
            db.execute(
                "INSERT INTO assistant_threads(thread_id, project_id, workspace_root, owner, title, "
                "active_harness_id, status, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(thread_id) DO NOTHING",
                (thread_id, self.project, self.root, self.owner, title, harness, status, now, now),
            )
            row = self._thread(db, thread_id)
            uid = state.get("experiment_uid")
            if run and uid:
                db.execute("INSERT OR IGNORE INTO assistant_bindings VALUES(?,?)", (thread_id, uid))
            binding = db.execute(
                "SELECT experiment_uid FROM assistant_bindings WHERE thread_id=?", (thread_id,)
            ).fetchone()
            if binding and binding["experiment_uid"] != uid:
                raise ValueError("当前对话已绑定其他实验")
            if row["latest_run_dir"] and row["bound_experiment_id"] != run:
                raise ValueError("已有对话不能切换实验")
            seq = row["last_seq"]
            consumed = row["message_count"]
            if consumed > len(messages):
                raise ValueError("对话记录已更新，请重新打开")
            for entry in messages[consumed:]:
                turn = str(state.get("revision", 1))
                if entry.get("steps"):
                    seq += 1
                    _append(db, thread_id, seq, "tool_step", turn, {"steps": entry["steps"]}, now)
                seq += 1
                if entry["role"] == "harness_switched":
                    _append(db, thread_id, seq, "harness_switched", turn, entry, now)
                    continue
                kind = "user_message" if entry["role"] == "user" else "assistant_message"
                _append(db, thread_id, seq, kind, turn, {"text": entry["text"]}, now)
            if (
                consumed < len(messages)
                and state.get("draft_revision") == state.get("revision")
                and state.get("draft_sha256")
            ):
                prior = db.execute(
                    "SELECT turn_id FROM assistant_events WHERE thread_id=? AND kind='draft_updated' "
                    "ORDER BY seq DESC LIMIT 1",
                    (thread_id,),
                ).fetchone()
                if not prior or prior["turn_id"] != turn:
                    seq += 1
                    draft = {"config_sha256": state["draft_sha256"], "changed_lines": state.get("changed_lines", [])}
                    _append(db, thread_id, seq, "draft_updated", turn, draft, now)
            db.execute(
                "UPDATE assistant_threads SET active_harness_id=?, model_connection_id=?, bound_experiment_id=?, "
                "latest_run_dir=?, status=?, last_seq=?, message_count=?, updated_at=? WHERE thread_id=?",
                (
                    harness,
                    state.get("planner_profile"),
                    run,
                    run_dir,
                    status,
                    seq,
                    len(messages),
                    now,
                    thread_id,
                ),
            )

    def history(self, thread_id: str):
        """Reconstruct messages without reading or reviving any execution state."""
        messages = []
        steps = []
        for event in self.events(thread_id):
            kind, payload = event["kind"], event["payload"]
            if kind == "harness_switched":
                messages.append(payload)
            if kind == "tool_step":
                steps = payload["steps"]
            if kind in ("assistant_message", "user_message") and "text" in payload:
                entry = {"role": kind.removesuffix("_message"), "text": payload["text"]}
                if steps and kind == "assistant_message":
                    entry["steps"] = steps
                messages.append(entry)
                steps = []
        return messages

    @staticmethod
    def _card(row) -> ActionProposal:
        card = dict(row)
        card.pop("binding_sha256")
        card["plan_summary"] = json.loads(card["plan_summary"])
        for key in ("requires_host_auth_ack", "host_auth_ack_checked"):
            card[key] = bool(card[key])
        return card

    def _proposal(self, db, proposal_id):
        row = db.execute("SELECT * FROM action_proposals WHERE proposal_id=?", (proposal_id,)).fetchone()
        if row is None:
            raise ValueError("未找到此操作")
        self._thread(db, row["thread_id"])
        return row

    def _publish_card(self, db, proposal_id, kind):
        card = self._card(self._proposal(db, proposal_id))
        thread_id = card["thread_id"]
        seq = self._thread(db, thread_id)["last_seq"] + 1
        now = time.time()
        _append(db, thread_id, seq, kind, str(card["revision"]), card, now)
        db.execute("UPDATE assistant_threads SET last_seq=?, updated_at=? WHERE thread_id=?", (seq, now, thread_id))
        return card

    def _resolve(self, db, proposal_id, status, *, run_dir=None, reason=None, ack=False):
        resolved_at = None if status == "executing" else time.time()
        db.execute(
            "UPDATE action_proposals SET status=?,resolved_at=?,result_run_dir=?,failure_reason=?,"
            "host_auth_ack_checked=MAX(host_auth_ack_checked,?) WHERE proposal_id=?",
            (status, resolved_at, run_dir, reason, ack, proposal_id),
        )
        return self._publish_card(db, proposal_id, "proposal_resolved")

    def latest_proposal(self, thread_id, *, read_binding=None):
        with self._transaction(write=read_binding is not None) as db:
            row = db.execute(
                "SELECT p.* FROM action_proposals p JOIN assistant_threads t ON t.thread_id=p.thread_id "
                "WHERE p.thread_id=? AND t.workspace_root=? AND t.owner=? ORDER BY p.seq DESC LIMIT 1",
                (thread_id, self.root, self.owner),
            ).fetchone()
            if not row:
                return None
            card = self._card(row)
            if read_binding and row["status"] == "pending":
                if read_binding(card) != (row["config_sha256"], row["binding_sha256"]):
                    return self._resolve(db, row["proposal_id"], "superseded")
            return card

    def propose(self, thread_id, revision, action, experiment, digest, binding, summary, requires_ack):
        """Offer an operation and retire any previous card in the same transaction."""
        with self._transaction(write=True) as db:
            thread = self._thread(db, thread_id)
            if thread["status"] == "running_turn":
                raise ValueError("请先等待当前回复完成")
            active = db.execute(
                "SELECT * FROM action_proposals WHERE thread_id=? AND status IN ('pending','executing')", (thread_id,)
            ).fetchone()
            if active:
                if active["status"] == "executing":
                    raise ValueError("上一项操作正在执行")
                self._resolve(db, active["proposal_id"], "superseded")
            seq = self._thread(db, thread_id)["last_seq"] + 1
            proposal_id = uuid.uuid4().hex
            db.execute(
                "INSERT INTO action_proposals(proposal_id,thread_id,seq,revision,action,experiment_id,"
                "config_sha256,binding_sha256,plan_summary,requires_host_auth_ack,status,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,'pending',?)",
                (
                    proposal_id,
                    thread_id,
                    seq,
                    revision,
                    action,
                    experiment,
                    digest,
                    binding,
                    json.dumps(summary, ensure_ascii=False),
                    requires_ack,
                    time.time(),
                ),
            )
            return self._publish_card(db, proposal_id, "action_proposal")

    def decide(self, proposal_id, thread_id, *, approve, ack=False, read_binding=None):
        """Claim once before any execution. A stale approval commits its invalidation."""
        with self._transaction(write=True) as db:
            row = self._proposal(db, proposal_id)
            if row["thread_id"] != thread_id:
                raise ValueError("提案与当前对话不匹配")
            if row["status"] != "pending":
                raise ValueError("此操作已处理或被替代，请刷新对话")
            if not approve:
                return self._resolve(db, proposal_id, "rejected")
            if self._thread(db, thread_id)["status"] == "running_turn":
                raise ValueError("请先等待当前回复完成")
            if row["requires_host_auth_ack"] and ack is not True:
                raise ValueError("请先确认使用宿主机登录态及外部计费风险")
            if read_binding(self._card(row)) != (row["config_sha256"], row["binding_sha256"]):
                return self._resolve(db, proposal_id, "superseded")
            return self._resolve(db, proposal_id, "executing", ack=ack is True and bool(row["requires_host_auth_ack"]))

    def finish(self, proposal_id, *, run_dir=None, error=None):
        with self._transaction(write=True) as db:
            if self._proposal(db, proposal_id)["status"] != "executing":
                raise ValueError("该操作没有获得执行授权")
            status = "failed" if error is not None else "executed"
            return self._resolve(db, proposal_id, status, run_dir=run_dir, reason=error)

    def delete(self, thread_id: str):
        with self._transaction(write=True) as db:
            row = self._thread(db, thread_id)
            if row["status"] == "running_turn":
                raise ValueError("请先等待或停止当前回复")
            if db.execute(
                "SELECT 1 FROM action_proposals WHERE thread_id=? AND status='executing'", (thread_id,)
            ).fetchone():
                raise ValueError("正在执行确认的操作，请稍后再删除")
            db.execute("DELETE FROM assistant_threads WHERE thread_id=?", (thread_id,))


def config_directory(identity: str = "standalone") -> Path:
    home = corsi_home()
    folder = home / "config"
    if identity != "standalone":
        folder = folder / "workswarm" / hashlib.sha256(identity.encode()).hexdigest()
    if folder.resolve() != folder:
        raise ValueError("模型设置目录不能指向其他位置")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def config_lock(folder: Path):
    """Serialize revision checks and publication across Lab services for different roots."""
    return _file_lock(folder / ".settings.lock")


def pipeline_lock(run: Path):
    """Keep an MCP-launched pipeline observable across prepare, init and run handoffs."""
    return _file_lock(run / ".lab-pipeline.lock")


def pipeline_active(run: Path) -> bool:
    from filelock import lock_descriptor

    path = run / ".lab-pipeline.lock"
    if not path.is_file() or path.is_symlink():
        return False
    try:
        with path.open("rb") as stream:
            return not lock_descriptor(stream.fileno(), blocking=False)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        return False


def dispatch_lock(directory: Path):
    """The OS releases the per-thread lock even if a dispatching host exits."""
    return _file_lock(directory / ".dispatch.lock")


@contextmanager
def _file_lock(path: Path):
    if path.is_symlink():
        raise ValueError("无效的锁文件")
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            if not stream.tell():
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _workspace_home(owner):
    return corsi_home() if owner == "standalone" else config_directory(owner)


def _make_workspace_id(resolved_path: Path) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", resolved_path.name.lower()).strip("-") or "workspace"
    digest = hashlib.sha256(str(resolved_path).encode("utf-8")).hexdigest()[:8]
    return f"{slug[:32]}-{digest}"


def _read_unified_registry(home: Path) -> tuple[dict, list[dict]]:
    """Read the unified workspaces.json schema, migrating legacy 'projects' entries on read."""
    path = home / "workspaces.json"
    if path.is_symlink():
        raise ValueError("项目清单不能为符号链接")
    if not path.is_file():
        return {"schema_version": 1, "workspaces": []}, []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema_version": 1, "workspaces": []}, []
    if not isinstance(data, dict):
        return {"schema_version": 1, "workspaces": []}, []
    normalized: list[dict] = []
    seen_paths: set[str] = set()
    raw_workspaces = data.get("workspaces")
    if isinstance(raw_workspaces, list):
        for item in raw_workspaces:
            if not isinstance(item, dict):
                continue
            raw_path = item.get("path") or item.get("workspace_root")
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            resolved = str(Path(raw_path).expanduser().resolve())
            if resolved in seen_paths or item.get("kind") == "default":
                if item.get("kind") == "default":
                    normalized.append(item)
                continue
            seen_paths.add(resolved)
            ws_path = Path(resolved)
            name = item.get("name")
            label = name.strip() if isinstance(name, str) and name.strip() else ws_path.name or resolved
            raw_id = item.get("id")
            ws_id = raw_id if isinstance(raw_id, str) and raw_id else _make_workspace_id(ws_path)
            raw_runs = item.get("runs_dir")
            runs_dir = raw_runs if isinstance(raw_runs, str) and raw_runs else str(ws_path / "local_runs")
            normalized.append(
                {
                    "id": ws_id,
                    "name": label,
                    "path": resolved,
                    "kind": "project",
                    "runs_dir": runs_dir,
                    "created_at": item.get("created_at") if isinstance(item.get("created_at"), str) else None,
                    "last_used_at": item.get("last_used_at") if isinstance(item.get("last_used_at"), str) else None,
                }
            )
    raw_projects = data.get("projects")
    if isinstance(raw_projects, list):
        for item in raw_projects:
            if not isinstance(item, dict):
                continue
            raw_path = item.get("workspace_root") or item.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            resolved = str(Path(raw_path).expanduser().resolve())
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            ws_path = Path(resolved)
            name = item.get("name")
            label = name.strip() if isinstance(name, str) and name.strip() else ws_path.name or resolved
            normalized.append(
                {
                    "id": _make_workspace_id(ws_path),
                    "name": label,
                    "path": resolved,
                    "kind": "project",
                    "runs_dir": str(ws_path / "local_runs"),
                    "created_at": None,
                    "last_used_at": None,
                }
            )
    payload = {key: value for key, value in data.items() if key != "projects"}
    payload["schema_version"] = 1
    payload["workspaces"] = normalized
    return payload, [item for item in normalized if item.get("kind") != "default"]


def workspaces(owner: str = "standalone") -> list[dict[str, str]]:
    _, projects = _read_unified_registry(_workspace_home(owner))
    return [
        {
            "project_id": project_id(Path(item["path"])),
            "workspace_root": item["path"],
            "name": item["name"],
        }
        for item in projects
    ]


def _registry_lock(home, owner):
    if owner != "standalone":
        return config_lock(home)
    from filelock import FileLock

    path = home / "workspaces.json.lock"
    if path.is_symlink():
        raise ValueError("无效的锁文件")
    return FileLock(str(path))


def register_workspace(root: Path, owner: str = "standalone") -> None:
    """Enroll local startup roots or a connected Gateway user's validated project."""
    home = _workspace_home(owner)
    root = root.resolve()
    folders: list[tuple[Path, str, Path]] = [(root, root.name or str(root), root / "local_runs")]
    if owner == "standalone":
        official = official_workspace()
        if official.resolve() != official:
            raise ValueError("官方案例工作区不能为符号链接")
        official.mkdir(mode=0o700, parents=True, exist_ok=True)
        official_runs = corsi_home(create=False) / "runs"
        official_runs.mkdir(mode=0o700, parents=True, exist_ok=True)
        official_entry = (official, "官方案例", official_runs)
        folders = [official_entry, *folders] if root != official else [official_entry]
    with _registry_lock(home, owner):
        payload, _ = _read_unified_registry(home)
        entries = payload["workspaces"]
        known = {item.get("path") for item in entries if item.get("kind") != "default"}
        changed = False
        now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
        for folder, title, runs_dir in folders:
            folder_str = str(folder)
            if folder_str in known:
                continue
            entries.append(
                {
                    "id": _make_workspace_id(folder),
                    "name": title,
                    "path": folder_str,
                    "kind": "project",
                    "runs_dir": str(runs_dir),
                    "created_at": now,
                    "last_used_at": now,
                }
            )
            known.add(folder_str)
            changed = True
        if not changed and (home / "workspaces.json").is_file():
            # Also skip rewriting when already in unified format without legacy "projects".
            try:
                raw = json.loads((home / "workspaces.json").read_text(encoding="utf-8"))
                if isinstance(raw, dict) and "projects" not in raw and isinstance(raw.get("workspaces"), list):
                    return
            except (OSError, ValueError):
                pass
        with tempfile.NamedTemporaryFile("w", dir=home, encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(payload, stream, ensure_ascii=False, indent=2)
        try:
            os.replace(temporary, home / "workspaces.json")
        finally:
            temporary.unlink(missing_ok=True)
