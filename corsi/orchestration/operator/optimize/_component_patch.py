# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded component edit staging before committing candidate bytes."""

from corsi.harness.registry import resource_validator


class _Patch:
    """Stage A's ordered operations without granting extra candidate authority."""

    def __init__(self, candidate, budget, *, agent_validator=None):
        self.candidate, self.budget = candidate, budget
        self.agent_validator = agent_validator or resource_validator()
        self.before = {path: candidate.read_bytes(path) for path in candidate.list_paths()}
        self.files, self.operations = dict(self.before), 0

    def access(self, path):
        return self.candidate.access(path)

    def list_paths(self):
        return sorted(self.files)

    def read_bytes(self, path):
        return self.files[path]

    def _reserve(self, path):
        if self.access(path) != "editable":
            raise ValueError("Component operation targets a non-editable resource")
        self.operations += 1
        if self.operations > self.budget:
            raise ValueError("Component patch exceeds edit budget")

    def write_bytes(self, path, content):
        self._reserve(path)
        if path == "agent.yaml":
            self.agent_validator(content)
        self.files[path] = content

    def delete(self, path):
        self._reserve(path)
        if path == "agent.yaml":
            raise ValueError("Agent resource configuration cannot be deleted")
        del self.files[path]

    def commit(self):
        changed = []
        for path in sorted(set(self.before) | set(self.files)):
            if self.before.get(path) != self.files.get(path):
                if path in self.files:
                    self.candidate.write_bytes(path, self.files[path])
                else:
                    self.candidate.delete(path)
                changed.append(path)
        return changed
