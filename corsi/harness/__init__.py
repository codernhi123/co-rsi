# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Built-in execution backends; independent of the evolution kernel."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from corsi.harness.liteagent import LiteAgent

DEFAULT_AGENT = "liteagent"

__all__ = ["LiteAgent", "DEFAULT_AGENT"]


def __getattr__(name):
    if name == "LiteAgent":
        from corsi.harness.liteagent import LiteAgent

        return LiteAgent
    raise AttributeError(f"{__name__!r} has no attribute {name!r}")
