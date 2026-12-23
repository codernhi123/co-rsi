# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Send events to the LiteAgent execution host."""

from time import monotonic


class Trace:
    def __init__(self, emit):
        self.emit = emit
        self.start = monotonic()

    def event(self, kind, **fields):
        self.emit(dict(kind=kind, t=round(monotonic() - self.start, 3), **fields))
