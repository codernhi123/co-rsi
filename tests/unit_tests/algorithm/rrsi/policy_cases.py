# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared test components for rrsi policy fixtures."""

from types import SimpleNamespace

from corsi.algorithm.rrsi.orchestrator import normalize_search


def config(**overrides):
    return normalize_search(
        dict(
            algorithm="rrsi",
            feedback_scope="val_aggregates",
            noise_band=0.02,
            noise_note="synthetic fixture, not a real noise calibration",
            **overrides,
        ),
        8,
    )


def report(**overrides):
    r = dict(
        split="val",
        complete=True,
        coverage=1.0,
        metrics=dict(score=0.8, tokens=100),
        conditions=dict(metrics=dict(tokens=dict(direction="minimize", unit="token"))),
        items=[dict(status="graded")],
    )
    r.update(overrides)
    return r


class Model:
    def __init__(self, answer):
        self.answer = answer

    async def invoke(self, **kwargs):
        if isinstance(self.answer, Exception):
            raise self.answer
        return SimpleNamespace(content=self.answer, finish_reason="stop")


class Workspace:
    def __init__(self):
        self.files = {"prompts/system.md": b"general instruction"}

    def list_paths(self):
        return tuple(self.files)

    @staticmethod
    def access(path):
        return "editable"

    def read_bytes(self, path):
        return self.files[path]

    def write_bytes(self, path, value):
        self.files[path] = value
