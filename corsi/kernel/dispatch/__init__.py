# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Kernel task dispatch, worker construction, and preflight helpers."""

from importlib import import_module

_EXPORTS = (
    "ExecutionFailed",
    "ExecutionUncertain",
    "ProcessExecutor",
    "RecoverableExecutionError",
    "decode",
    "encode",
    "publish",
    "read",
)


def __dir__():
    return sorted([*globals(), *_EXPORTS])


def __getattr__(name):
    if name in _EXPORTS:
        return getattr(import_module(".worker", __name__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
