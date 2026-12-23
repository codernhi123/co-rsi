from typing import Any


class GorillaFileSystem:
    """Offline mock simulator matching basic GorillaFileSystem APIs for unit tests."""

    def __init__(self) -> None:
        self.cwd = "/"
        self.dirs: set[str] = {"/"}
        self.files: dict[str, str] = {}

    def _load_scenario(self, config: dict[str, Any], long_context: bool = False) -> None:
        self.cwd = "/"
        self.dirs = {"/"}
        self.files = {}
        root = config.get("root") if isinstance(config, dict) else None
        if isinstance(root, dict):
            self._populate("/", root)

    def _populate(self, base: str, tree: dict[str, Any]) -> None:
        for name, spec in tree.items():
            path = (base.rstrip("/") + "/" + name) if base != "/" else ("/" + name)
            if isinstance(spec, dict) and spec.get("type") == "directory":
                self.dirs.add(path)
                self._populate(path, spec.get("contents") or {})
            elif isinstance(spec, dict) and spec.get("type") == "file":
                self.files[path] = str(spec.get("content") or "")

    def _resolve(self, target: str) -> str:
        if target.startswith("/"):
            raw = target
        elif target == "..":
            parts = [p for p in self.cwd.strip("/").split("/") if p]
            return "/" + "/".join(parts[:-1]) if parts else "/"
        else:
            raw = (self.cwd.rstrip("/") + "/" + target) if self.cwd != "/" else ("/" + target)
        parts: list[str] = []
        for p in raw.split("/"):
            if not p or p == ".":
                continue
            if p == "..":
                if parts:
                    parts.pop()
            else:
                parts.append(p)
        return "/" + "/".join(parts)

    def cd(self, folder: str) -> dict[str, str]:
        dest = self._resolve(folder)
        if dest not in self.dirs:
            return {"error": f"Directory not found: {folder}"}
        self.cwd = dest
        return {"current_working_directory": self.cwd}

    def ls(self, a: bool = False) -> dict[str, list[str]]:
        prefix = self.cwd.rstrip("/") + "/" if self.cwd != "/" else "/"
        items: list[str] = []
        for d in sorted(self.dirs):
            if d != self.cwd and d.startswith(prefix) and "/" not in d[len(prefix) :]:
                items.append(d[len(prefix) :])
        for f in sorted(self.files):
            if f.startswith(prefix) and "/" not in f[len(prefix) :]:
                name = f[len(prefix) :]
                if a or not name.startswith("."):
                    items.append(name)
        return {"current_working_directory_content": sorted(items)}

    def mkdir(self, dir_name: str) -> dict[str, str]:
        dest = self._resolve(dir_name)
        self.dirs.add(dest)
        return {"created": dest}

    def touch(self, file_name: str) -> dict[str, str]:
        dest = self._resolve(file_name)
        self.files.setdefault(dest, "")
        return {"touched": dest}

    def echo(self, content: str, file_name: str | None = None) -> dict[str, str]:
        if file_name is None:
            return {"terminal_output": content}
        dest = self._resolve(file_name)
        self.files[dest] = content
        return {"written": dest}

    def cat(self, file_name: str) -> dict[str, str]:
        dest = self._resolve(file_name)
        if dest not in self.files:
            return {"error": f"File not found: {file_name}"}
        return {"file_content": self.files[dest]}

    def mv(self, source: str, destination: str) -> dict[str, str]:
        src = self._resolve(source)
        dst = self._resolve(destination)
        if src not in self.files:
            return {"error": f"Source not found: {source}"}
        if dst in self.dirs:
            dst = (dst.rstrip("/") + "/" + src.rsplit("/", 1)[-1]) if dst != "/" else ("/" + src.rsplit("/", 1)[-1])
        self.files[dst] = self.files.pop(src)
        return {"result": f"moved {src} to {dst}"}

    def grep(self, file_name: str, pattern: str) -> dict[str, list[str]]:
        dest = self._resolve(file_name)
        if dest not in self.files:
            return {"error": [f"File not found: {file_name}"]}
        hits = [ln for ln in self.files[dest].splitlines() if pattern in ln]
        return {"matching_lines": hits}
