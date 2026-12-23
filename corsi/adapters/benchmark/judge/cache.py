# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Content-addressed Judge call cache (design D-12). Only successful calls are stored."""

import hashlib
import json
import os


def sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _key(parts) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def pairwise_key(doc_a: str, doc_b: str, task_id: str, role: str, conditions: dict) -> str:
    """Key a comparison by content hashes, task, direction, rubric, prompt, model, and decoding."""
    return _key([sha(doc_a), sha(doc_b), task_id, role, json.dumps(conditions, sort_keys=True)])


def rubric_key(doc: str, task_id: str, role: str, index: int, conditions: dict) -> str:
    """Per sample index, so the L1 samples are cached and resumed separately."""
    return _key([sha(doc), task_id, role, str(index), json.dumps(conditions, sort_keys=True)])


class JudgeCache:
    """One JSON file per key holding the structured call record (verdict + usage), not prompts.

    ``root=None`` disables caching.
    """

    def __init__(self, root):
        self.root = os.fspath(root) if root else None
        if self.root:
            os.makedirs(self.root, exist_ok=True)

    def _path(self, key):
        return os.path.join(self.root, key[:2], key + ".json")

    def get(self, key):
        if not self.root or not os.path.exists(self._path(key)):
            return None
        with open(self._path(key), encoding="utf-8") as f:
            value = json.load(f)
        value["cache_hit"] = True
        return value

    def put(self, key, value):
        if not self.root:
            return
        p = self._path(key)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = f"{p}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dict(value, cache_hit=False), f, ensure_ascii=False)
        os.replace(tmp, p)
