# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""On-demand history queries for the trusted LiteAgent editing runtime."""

import json

from corsi.kernel.state.history import WorkerHistory
from corsi.substrate.sandbox.payload import HISTORY_REQUEST_BYTES


def attach_history(bundle, deadline):
    service = WorkerHistory("/tmp/task", deadline, ready_marker=True)

    async def query(arguments, _invocation):
        if len(json.dumps(arguments, ensure_ascii=False).encode()) > HISTORY_REQUEST_BYTES:
            return '{"error":"Worker history request exceeds transport limit"}'
        return json.dumps(service.query(arguments), ensure_ascii=False)

    bundle.register_tool(
        {
            "name": "history_query",
            "description": (
                "Browse candidates, public Train feedback, readable snapshot paths, "
                "or published execution evidence for a Train task. Omit path or name to list "
                "available entries. Use next_offset for subsequent pages."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": [
                            "candidates",
                            "evaluation",
                            "snapshot_view",
                            "execution_artifacts",
                        ],
                    },
                    "evaluation_id": {"type": "string"},
                    "snapshot_id": {"type": "string"},
                    "path": {"type": "string"},
                    "task_id": {"type": "string"},
                    "repetition": {"type": "integer"},
                    "name": {"type": "string"},
                    "scope": {"type": "string"},
                    "anchor": {"type": "string"},
                    "status": {
                        "type": "string",
                        "description": "Candidate terminal or algorithm verdict, for example dead.",
                    },
                    "offset": {"type": "integer"},
                    "limit": {"type": "integer"},
                },
                "required": ["kind"],
                "additionalProperties": False,
            },
        },
        query,
        delegable=False,
    )
