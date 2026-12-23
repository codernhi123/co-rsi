# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline native-session double, exercised through the real command dispatcher.

This verifies the mutator contract, not Jiuwen's own history loader. No model or
network client is imported and no production behavior selects this driver.
"""

import time
from pathlib import Path

from corsi.adapters.worker.continuous_session.driver import DriverCapabilities, SessionDriver
from corsi.adapters.worker.continuous_session.manager import TURN_IDENTITY, read_json, write_json


class OfflineSessionDriver(SessionDriver):
    backend = "offline-test"
    capabilities = DriverCapabilities(True, True, False, True)

    def normalize_config(self, config):
        if not isinstance(config, dict) or set(config) - {"mode", "env_names"}:
            raise ValueError("Invalid offline fixture settings")
        mode = config.get("mode", "edit")
        if mode not in (
            "edit",
            "readonly",
            "missing_receipt",
            "failed_receipt",
            "wrong_session",
            "hang",
            "hang-second-attempt",
        ):
            raise ValueError("Invalid offline fixture mode")
        if config.get("env_names") != ["PYTHONPATH"]:
            raise ValueError("Fixture needs the explicit test-module import path")
        return dict(mode=mode, env_names=["PYTHONPATH"])

    def run_turn(self, turn, workspace, prompt_file, state_dir):
        config = self.normalize_config(turn["driver"])
        prompt = prompt_file.read_text(encoding="utf-8")
        if not ("DIAGNOSIS:" in prompt and "ATTEMPT HISTORY:" in prompt):
            raise AssertionError
        if not ("not visible" not in prompt):
            raise AssertionError
        if "current WORKSPACE contains the parent chosen by CO-RSI" not in prompt:
            raise AssertionError
        if "outer wall-clock limit, including API waits" not in prompt:
            raise AssertionError
        checkpoint = Path(turn["directory"]) / "offline-native.json"
        previous = read_json(checkpoint) if checkpoint.exists() else None
        if previous is None:
            if turn["previous_session_id"] is not None:
                raise AssertionError
            session_id, history = "offline-native-session", []
        else:
            if not (turn["previous_session_id"] == previous["session_id"]):
                raise AssertionError
            session_id, history = previous["session_id"], previous["history"]
        parent = workspace.joinpath("main.py").read_text(encoding="utf-8")
        history.append(
            dict(
                attempt_id=turn["attempt_id"],
                parent=parent,
                parent_snapshot=turn["parent_snapshot"],
                prompt=prompt,
            )
        )
        write_json(checkpoint, dict(session_id=session_id, history=history))
        mode = config["mode"]
        if mode == "hang" or mode == "hang-second-attempt" and turn["attempt_id"] == "attempt-1":
            time.sleep(60)
        workspace.joinpath("main.py").write_text(parent + "# edited by offline turn\n", encoding="utf-8")
        if mode == "readonly":
            workspace.joinpath("reference.txt").write_text("tampered", encoding="utf-8")
        if mode == "missing_receipt":
            return dict(status="completed")
        fields = {
            key: turn[key]
            for key in TURN_IDENTITY
        }
        write_json(
            Path(turn["receipt_path"]),
            dict(
                fields,
                status="failed" if mode == "failed_receipt" else "completed",
                dispatched=True,
                safe_to_resume=mode != "failed_receipt",
                native_session_id="wrong-session" if mode == "wrong_session" else session_id,
                resumed=bool(previous),
                history_evidence=dict(prior_turns=len(history) - 1),
                lifecycle=dict(process_exited=True),
            ),
        )
        return dict(status="completed", native_session_id=session_id)
