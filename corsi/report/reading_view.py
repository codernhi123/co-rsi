# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Operation-scoped native copies; public readers still validate every fact.

No model, persistent cache, or alternative report format lives here. Copies are
restricted to committed references and the public reader's supporting files.
"""

import hashlib
import json
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps
from pathlib import Path

from corsi.contracts.models import validate_relative_path
from corsi.report.reporting import read_report as _public_report

_current = ContextVar("corsi_reading_view", default=None)


class _Source:
    """Bounded directory descriptors prevent symlink traversal and repeated stat."""

    def __init__(self, root):
        self.fds = {"": os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, mode=0o700)}

    def directory(self, parts):
        key = "/".join(parts)
        if key not in self.fds:
            parent = self.directory(parts[:-1])
            descriptor = os.open(
                parts[-1],
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                mode=0o700,
                dir_fd=parent,
            )
            try:
                if len(self.fds) >= 128:
                    old = next(k for k in self.fds if k)
                    os.close(self.fds.pop(old))
                self.fds[key] = descriptor
            finally:
                if key not in self.fds:
                    os.close(descriptor)
        return self.fds[key]

    @contextmanager
    def open(self, relative):
        validate_relative_path(relative)
        parts = relative.split("/")
        descriptor = os.open(
            parts[-1],
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            mode=0o600,
            dir_fd=self.directory(parts[:-1]),
        )
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Reading view requires a regular file: " + relative)
            yield stream

    def read(self, relative):
        with self.open(relative) as stream:
            return stream.read()

    def files(self, relative):
        parts = relative.split("/")
        try:
            names = sorted(os.listdir(self.directory(parts)))
        except FileNotFoundError:
            return
        for name in names:
            info = os.stat(name, dir_fd=self.directory(parts), follow_symlinks=False)
            path = relative + "/" + name
            if stat.S_ISLNK(info.st_mode):
                raise ValueError("Reading view rejects symlinks: " + path)
            if stat.S_ISDIR(info.st_mode):
                yield from self.files(path)
            elif stat.S_ISREG(info.st_mode):
                yield path
            else:
                raise ValueError("Reading view rejects special files: " + path)

    def close(self):
        for descriptor in self.fds.values():
            os.close(descriptor)


class _Reading:
    def __init__(self, temporary):
        self.temporary = Path(temporary)
        self.views = {}
        self.reports = {}

    def directory(self, source, sequence):
        if source in self.views:
            view, committed = self.views[source]
            if sequence is not None and sequence != committed:
                raise ValueError("Cannot mix committed prefixes within one reading")
            return view
        view = self.temporary / hashlib.sha256(str(source).encode()).hexdigest()
        view.mkdir()
        reader = _Source(source)
        try:
            raw = reader.read("archive.jsonl")
            lines = raw.splitlines(keepends=True)
            artifacts, committed, retained = set(), None, []
            for index, line in enumerate(lines):
                try:
                    record = json.loads(line)
                except ValueError:
                    if sequence is not None or index != len(lines) - 1:
                        raise
                    retained.append(line)  # Public Archive decides partial-tail validity.
                    break
                if (
                    not isinstance(record, dict)
                    or type(record.get("sequence")) is not int
                    or not isinstance(record.get("event"), dict)
                ):
                    raise ValueError("Invalid committed history envelope")
                if sequence is not None and record["sequence"] > sequence:
                    break
                retained.append(line)
                committed = record["sequence"]
                references = record["event"].get("artifacts", [])
                if not isinstance(references, list):
                    raise ValueError("Invalid committed artifact references")
                for ref in references:
                    if not isinstance(ref, dict) or not isinstance(ref.get("path"), str):
                        raise ValueError("Invalid committed artifact reference")
                    if ref["path"] == "archive.jsonl":
                        raise ValueError("Archive cannot reference itself")
                    validate_relative_path(ref["path"])
                    artifacts.add(ref["path"])
            if sequence is not None and committed != sequence:
                raise ValueError("Requested committed prefix does not exist")
            prefix = b"".join(retained)
            (view / "archive.jsonl").write_bytes(prefix)
            artifacts.update(p for p in reader.files("snapshots") if p.endswith(".json"))
            artifacts.update(reader.files(".corsi-store/objects"))
            artifacts.update(p for p in reader.files("evaluations") if p.endswith("/0.json"))
            for name in ("run-format.json", "preparation/prices.yaml"):
                try:
                    content = reader.read(name)
                except FileNotFoundError:
                    continue
                destination = view / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(content)
            for name in sorted(artifacts):
                validate_relative_path(name)
                destination = view / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                if name.startswith("execution-artifacts/"):
                    with reader.open(name) as origin, destination.open("wb") as output:
                        shutil.copyfileobj(origin, output, length=1024 * 1024)
                else:
                    destination.write_bytes(reader.read(name))
            if not reader.read("archive.jsonl").startswith(prefix):
                raise ValueError("Committed source history changed during reading")
        finally:
            reader.close()
        self.views[source] = view, committed
        return view


@contextmanager
def reading_scope():
    if _current.get() is not None:
        yield
        return
    with tempfile.TemporaryDirectory(prefix="corsi-reading-") as temporary:
        token = _current.set(_Reading(temporary))
        try:
            yield
        finally:
            _current.reset(token)


def scoped_reading(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with reading_scope():
            return function(*args, **kwargs)

    return wrapped


def reading_directory(directory, *, sequence=None):
    source = Path(directory).absolute()
    session = _current.get()
    if session is None or os.name != "posix":
        return source
    if any(path.is_symlink() for path in (source, *source.parents)):
        raise ValueError("Reading view source cannot contain symlinks")
    if not (source / "archive.jsonl").exists():
        return source  # Preserve the public reader's missing-input behavior.
    return session.directory(source, sequence)


@scoped_reading
def read_report(directory):
    session = _current.get()
    source = Path(directory).absolute()
    if source not in session.reports:
        session.reports[source] = _public_report(reading_directory(source))
    return deepcopy(session.reports[source])
