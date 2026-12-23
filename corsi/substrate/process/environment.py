# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bind run-local environment values without modifying the host process."""

import os
from contextlib import contextmanager
from contextvars import ContextVar

_bindings = ContextVar("corsi_environment_bindings", default=None)


def environment_bindings():
    """Capture only scoped overrides for work dispatched from another thread."""
    return dict(_bindings.get() or {})


@contextmanager
def bind_environment(overrides):
    token = _bindings.set({**environment_bindings(), **overrides})
    try:
        yield
    finally:
        _bindings.reset(token)


def environment_value(name):
    bindings = _bindings.get() or {}
    return bindings.get(name, os.environ.get(name))


def child_environment(bindings=None):
    """Build a subprocess environment; a bound None hides an inherited variable."""
    result = dict(os.environ)
    for name, value in (environment_bindings() if bindings is None else bindings).items():
        if value is None:
            result.pop(name, None)
        else:
            result[name] = value
    return result
