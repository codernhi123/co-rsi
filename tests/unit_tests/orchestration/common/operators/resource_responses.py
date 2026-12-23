# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared test components for resource policy."""

from types import SimpleNamespace


def edit(op="append", path="skills/main.md", content="Check evidence.", target=""):
    return dict(op=op, path=path, content=content, target=target)


class Model:
    def __init__(self, replies):
        self.replies, self.requests = iter(replies), []

    async def invoke(self, **kwargs):
        self.requests.append(kwargs)
        return dict(output=next(self.replies), error=None, records=[], agent_usage=dict(complete=True))


def context(model, records):
    return SimpleNamespace(
        model=model,
        record=lambda k, v: records.setdefault(k, v),
        config=dict(primary_metric="correct"),
    )
