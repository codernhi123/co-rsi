# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Action names and example payloads for the managed AHE workspace."""

from library.algorithms.ahe.operators.optimize.workspace_policy import DEFAULT_READ_LINES

MAX_WORKSPACE_ACTIONS = 4

WORKSPACE_ACTION_EXAMPLES = {
    "list": dict(prefix="optional directory or path prefix", offset=0),
    "search": dict(query="literal text", prefix="optional path prefix"),
    "read": dict(path="file", start=1, lines=DEFAULT_READ_LINES),
    "patch": dict(path="file", old="unique exact text", new="replacement"),
    "diff": dict(path="changed file"),
    "create": dict(path="new file", text="initial contents"),
    "delete": dict(path="file"),
}
WORKSPACE_ACTIONS = tuple(WORKSPACE_ACTION_EXAMPLES)
