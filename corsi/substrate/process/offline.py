# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Carry the current run's offline policy into its managed subprocesses."""

import os
from contextlib import contextmanager
from contextvars import ContextVar

OFFLINE_ENV = "CORSI_EXECUTION_OFFLINE"
_policy = ContextVar("execution_offline", default=None)


def is_offline():
    value = _policy.get()
    return os.environ.get(OFFLINE_ENV) == "1" if value is None else value


@contextmanager
def offline_policy(enabled):
    token = _policy.set(enabled or is_offline())
    try:
        yield
    finally:
        _policy.reset(token)
