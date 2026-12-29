# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Controlled edits for checkpoint and pipeline workspace delivery."""

from corsi.substrate.configuration import fields


class WorkspaceEdit:
    def __init__(self, fail_after_first=False):
        self.fail_after_first = fail_after_first

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {"fail_after_first": False})

    def optimize(self, candidate, diagnosis, ctx):
        candidate.write_bytes("solver.py", b"def solve():\n    return 2\n")
        ctx.record("first-write", dict(path="solver.py"))
        if self.fail_after_first:
            raise ValueError("failure after first write")
        candidate.write_bytes("solver.py", b"def solve():\n    return 3\n")

    def edit(self, workspace, request, ctx):
        from corsi.contracts.models import EditReceipt

        self.optimize(workspace, request, ctx)
        return EditReceipt(changed_paths=("solver.py",))
