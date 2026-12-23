# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Attach file operations authorized for the current task or edit scope."""

import os
import stat
from pathlib import Path

from corsi.contracts.models import ScopeSpec
from corsi.harness.liteagent.resources.runtime.workspace import resource_path
from corsi.substrate.storage.scope_guard import ScopeGuard

_TEXT_LIMIT = 1 << 20


class TaskFiles:
    """Apply the task's path policy before accessing any workspace file."""

    def __init__(self, workspace, editable_paths):
        self.root = Path(workspace).resolve(strict=True)
        self.scope = None
        self.allowed_writes = None
        if isinstance(editable_paths, dict):
            self.scope = ScopeGuard(ScopeSpec(**editable_paths))
        elif editable_paths is not None:
            self.allowed_writes = {self.checked_path(item) for item in editable_paths}

    def checked_path(self, name, *, modify=False):
        target = resource_path(self.root, name)
        relative = target.relative_to(self.root)
        if not relative.parts or any(os.path.normcase(p) in {".git", "__pycache__"} for p in relative.parts):
            raise ValueError("Reserved task path")
        if target.exists():
            info = target.stat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Expected a regular task file without hard links")
            if info.st_nlink != 1:
                readonly_hardlink = (
                    not modify
                    and self.scope is not None
                    and self.scope.resolve(relative.as_posix()) == "readonly"
                    and (info.st_mode & 0o222) == 0
                )
                if not readonly_hardlink:
                    raise ValueError("Expected a regular task file without hard links")
        if self.scope is not None:
            permission = self.scope.resolve(relative.as_posix())
            allowed = ("editable",) if modify else ("readonly", "editable")
            if permission not in allowed:
                raise ValueError("Task file access denied by scope")
        if modify and self.allowed_writes is not None:
            if target not in self.allowed_writes or not target.is_file():
                raise ValueError("Write requires an existing file in the edit list")
        return target

    async def list_files(self, _args, _ctx):
        rows = []
        pending = [self.root]
        while pending:
            entry = pending.pop()
            if entry != self.root:
                if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)():
                    continue
                if os.path.normcase(entry.name) in {".git", "__pycache__"}:
                    continue
            if entry.is_dir():
                pending.extend(sorted(entry.iterdir(), reverse=True))
                continue
            name = entry.relative_to(self.root).as_posix()
            try:
                self.checked_path(name)
            except ValueError:
                continue
            rows.append(name)
            if len(rows) == 1000:
                rows.append("[list limited to 1000 files]")
                break
        return "\n".join(rows)

    async def read_file(self, args, _ctx):
        target = self.checked_path(args.get("path"))
        if not target.is_file():
            raise ValueError("Expected an existing text file")
        with target.open("rb") as stream:
            payload = stream.read(_TEXT_LIMIT + 1)
        if len(payload) > _TEXT_LIMIT:
            raise ValueError("Text exceeds the 1 MiB read limit")
        return payload.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")

    async def write_file(self, args, _ctx):
        target = self.checked_path(args.get("path"), modify=True)
        text = args.get("content")
        if not isinstance(text, str):
            raise ValueError("Expected UTF-8 text")
        payload = text.encode("utf-8")
        if len(payload) > _TEXT_LIMIT:
            raise ValueError("Text exceeds the 1 MiB write limit")
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_bytes(payload)
        return "Wrote " + target.relative_to(self.root).as_posix()

    async def delete_file(self, args, _ctx):
        target = self.checked_path(args.get("path"), modify=True)
        if self.allowed_writes is not None:
            raise ValueError("The edit list allows updates only")
        target.unlink()
        return "Deleted " + target.relative_to(self.root).as_posix()


TOOLS = [
    {
        "name": "list_files",
        "description": "Show files visible within the task's workspace permissions.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "read_file",
        "description": "Read up to 1 MiB of UTF-8 text from a workspace-relative path.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "write_file",
        "description": "Save UTF-8 text at a workspace-relative path if edits are allowed there.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "delete_file",
        "description": "Remove a workspace file if its path permits edits.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
]


def attach(bundle, workspace, *, editable_paths=None):
    editor = TaskFiles(workspace, editable_paths)
    for schema in TOOLS:
        name = schema["name"]
        if name == "delete_file" and editor.allowed_writes is not None:
            continue
        bundle.register_tool(schema, getattr(editor, name))
    bundle.system_prompt += "\n\nUse task file tools with paths relative to the task directory."
