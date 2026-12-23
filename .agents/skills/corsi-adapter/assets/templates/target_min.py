# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline local Target; override run_candidate to bridge a team environment."""

from corsi.adapters.target.base import SnapshotTarget


class MinimalTarget(SnapshotTarget):
    execution_timeout = 5
    retry_safe = True

    def include_resource(self, path):
        return path == "answer.txt"

    def run_candidate(self, candidate, snapshot_id, task, *, timeout):
        return dict(
            status="completed",
            output=(candidate / "answer.txt").read_text(encoding="utf-8").strip(),
        )
