# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared bounded downloads and immutable source checks for text benchmarks."""

import hashlib
import json
import os
import tempfile
import urllib.request
from pathlib import Path

from corsi.substrate.storage._archive_storage import read_regular


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")


def fetch_sources(source, cache, *, offline=False, cancelled=lambda: False):
    root = Path(cache).absolute() / source["cache_key"]
    if root.is_symlink():
        raise ValueError("Dataset cache cannot be a symlink")
    root.mkdir(parents=True, exist_ok=True)
    for name, entry in source["files"].items():
        if Path(name).name != name or name in (".", ".."):
            raise ValueError("Invalid pinned source filename")
        path = root / name
        if path.is_symlink():
            raise ValueError("Dataset source cannot be a symlink")
        if path.exists():
            payload = read_regular(root, name)
        else:
            if offline:
                raise ValueError(f"Offline {source['benchmark']} source is missing: {name}")
            data = bytearray()
            with urllib.request.urlopen(entry["url"], timeout=60) as response:
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    if cancelled():
                        raise InterruptedError("Dataset preparation cancelled")
                    data.extend(chunk)
                    if len(data) > 16 * 1024 * 1024:
                        raise ValueError("Dataset source exceeds size limit")
            payload = bytes(data)
        if hashlib.sha256(payload).hexdigest() != entry["sha256"]:
            raise ValueError(f"Dataset source checksum changed: {name}")
        if not path.exists():
            staged = None
            try:
                with tempfile.NamedTemporaryFile(dir=root, delete=False) as stream:
                    staged = Path(stream.name)
                    stream.write(payload)
                os.replace(staged, path)
            finally:
                if staged is not None:
                    staged.unlink(missing_ok=True)
    return root


def full_pool(counts):
    return counts == {"train": "all", "val": "all", "test": "all"}
