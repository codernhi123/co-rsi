# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Image-side entry for one turn of an existing native session driver."""

import os
import time
from pathlib import Path

from corsi.adapters.worker.continuous_session.dispatch import dispatch_turn
from corsi.adapters.worker.continuous_session.manager import read_json, write_json


def main():
    root = Path("/tmp/task")
    state = root / "state"
    turn = read_json(state / "broker-session.json")
    receipt_path = state / "broker-session-receipt.json"
    turn.update(directory=str(state / "conversation"), receipt_path=str(receipt_path))
    driver = turn["driver"]
    if turn["backend"] == "jiuwenswarm":
        os.environ.update(
            {
                driver["api_key_env"]: "task-local-placeholder",
                driver["base_url_env"]: "http://model-egress:8080/v1",
            }
        )
    dispatch_turn(turn, root / "workspace", state / "TASK.md", state)
    receipt = read_json(receipt_path)
    write_json(receipt_path, dict(receipt, parent_snapshot=turn["parent_snapshot"], finished_at=time.time()))


if __name__ == "__main__":
    main()
