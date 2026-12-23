"""Offline native-session transport for the real tank group Recipe test."""

import re
from pathlib import Path

from corsi.adapters.worker.continuous_session.manager import TURN_IDENTITY, write_json
from corsi.substrate.configuration import fields
from tests.fixtures.continuous_session_driver import OfflineSessionDriver


class Driver(OfflineSessionDriver):
    def normalize_config(self, config):
        return fields(config, dict(env_names=["PYTHONPATH"]), ("trace",))

    def run_turn(self, turn, workspace, prompt_file, state_dir):
        config = self.normalize_config(turn["driver"])
        role = re.search(r"-agent-(\w+)$", turn["attempt_id"]).group(1)
        target = workspace / f"agents/{role}/policy.js"
        if role == "guardian":
            # A candidate execution fault must be scored and rejected, not crash
            # its opponents or silently replace the failed seat with a baseline.
            target.write_text("function act(o) { while(true) {} }", encoding="utf-8")
        else:
            target.write_text(target.read_text(encoding="utf-8") + "\n// offline candidate\n", encoding="utf-8")
        trace = Path(config["trace"])
        trace.mkdir(parents=True, exist_ok=True)
        write_json(trace / (role + ".json"), dict(sequence=turn["sequence"], role=role))
        receipt = {key: turn[key] for key in TURN_IDENTITY}
        receipt.update(
            status="completed",
            dispatched=True,
            safe_to_resume=True,
            native_session_id="tank-offline-" + role,
            resumed=False,
            history_evidence=dict(prior_turns=0),
            lifecycle=dict(process_exited=True),
        )
        write_json(Path(turn["receipt_path"]), receipt)
        return dict(status="completed", native_session_id=receipt["native_session_id"])
