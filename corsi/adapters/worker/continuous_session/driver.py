# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Backend contract for managed Worker sessions.

CO-RSI owns parent selection. The Worker manages leases, parent alignment and
delivery import. A driver owns native session startup/resumption, execution,
checkpointing and stop evidence.
"""

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class DriverCapabilities:
    native_resume: bool
    observable_model_messages: bool
    compaction_control: bool
    isolated_workspace: bool
    verified_fork: bool = False

    def validate_policy(self, policy):
        if policy not in ("best_effort", "full_required"):
            raise ValueError("Unknown history policy")
        if not self.native_resume:
            raise ValueError("The selected driver cannot resume a native session")
        if not self.isolated_workspace:
            raise ValueError("The selected driver cannot isolate the Agent workspace")
        if policy == "full_required" and not (self.observable_model_messages and self.compaction_control):
            raise ValueError("The selected driver cannot verify full uncompressed history")


class SessionDriver(ABC):
    """Implement this contract to add another Agent without changing Optimize.

    ``run_turn`` must write the identity-bound receipt at
    ``turn['receipt_path']`` on success and failure. Copy the fields in
    ``TURN_IDENTITY``, including ``call_key`` and ``attempt_id``. It may report
    ``safe_to_resume=True`` after dispatch only with verified native session
    identity and positive termination evidence for all owned execution.
    """

    backend: str
    capabilities: DriverCapabilities

    @abstractmethod
    def normalize_config(self, config: Mapping[str, Any]) -> dict:
        """Validate settings without starting an Agent or requesting a model."""

    @abstractmethod
    def run_turn(self, turn: dict, workspace: Path, prompt_file: Path, state_dir: Path) -> dict:
        """Start/resume, execute, capture delivery, checkpoint and verify stop."""

    @staticmethod
    def implementation_files() -> tuple[Path, ...]:
        """List extra runtime dependencies to bind to the frozen run identity.

        The adapter class's own source file is always included by the registry.
        """
        return ()
