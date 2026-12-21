# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Two-channel protocol for Benchmark-owned interactive task environments."""

from __future__ import annotations

import math
import re
from abc import ABC, abstractmethod
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

from corsi.contracts.benchmark import ArtifactRef, Task

TOOL_NAME_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class EnvironmentChannelError(RuntimeError):
    """Fatal interactive environment tool-channel failure (not a model argument error)."""


def validate_tool_schemas(tools: tuple[dict[str, Any], ...] | list[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    """Validate JSON-Schema function tool declarations exposed by an environment."""
    if not isinstance(tools, (list, tuple)) or not tools:
        raise ValueError("Interactive environment must declare at least one tool")
    seen: set[str] = set()
    validated: list[dict[str, Any]] = []
    for schema in tools:
        if not isinstance(schema, dict):
            raise ValueError("Interactive environment tool schema must be a mapping")
        name = schema.get("name")
        description = schema.get("description")
        parameters = schema.get("parameters")
        if not isinstance(name, str) or not TOOL_NAME_PATTERN.fullmatch(name):
            raise ValueError(f"Invalid interactive environment tool name: {name!r}")
        if name in seen:
            raise ValueError(f"Duplicate interactive environment tool name: {name}")
        if not isinstance(description, str) or not description.strip():
            raise ValueError(f"Interactive environment tool {name} requires a description")
        if not isinstance(parameters, dict) or parameters.get("type") != "object":
            raise ValueError(f"Interactive environment tool {name} requires object parameters")
        seen.add(name)
        validated.append(deepcopy(schema))
    return tuple(validated)


@dataclass(frozen=True)
class ToolCallEndpoint:
    """Untrusted data-plane endpoint passed to the Agent via host tool bridges."""

    url: str
    token: str
    timeout: float
    tools: tuple[dict[str, Any], ...]

    def __post_init__(self) -> None:
        if not isinstance(self.url, str) or not self.url.startswith("http://127.0.0.1:"):
            raise ValueError("Interactive environment tool endpoint must bind to loopback HTTP")
        if not isinstance(self.token, str) or not self.token:
            raise ValueError("Interactive environment tool endpoint requires an execute token")
        if (
            type(self.timeout) not in (int, float)
            or not math.isfinite(self.timeout)
            or self.timeout <= 0
        ):
            raise ValueError("Interactive environment tool endpoint requires a positive timeout")
        object.__setattr__(self, "tools", validate_tool_schemas(self.tools))

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "token": self.token,
            "timeout": float(self.timeout),
            "tools": [deepcopy(schema) for schema in self.tools],
        }


@dataclass(frozen=True)
class EnvironmentHandle:
    """Public execution handle returned to LocalTarget when an environment starts."""

    endpoint: ToolCallEndpoint
    prompt_addon: str = ""


class InteractiveEnvironment(ABC):
    """Benchmark-owned stateful environment managed by LocalTarget.

    The control plane (start/finish/close and any control token) stays exclusively
    inside the Target supervisor. The Agent only receives the data-plane
    ToolCallEndpoint via the host tool bridge.
    """

    @classmethod
    @abstractmethod
    def from_execution(cls, config: dict[str, Any], *, directory: Path, run_id: str) -> Self:
        """Instantiate an environment from validated execution workspace config."""

    @abstractmethod
    async def start(
        self,
        task: Task,
        env_input: dict[str, Any],
        *,
        snapshot_id: str,
        working_dir: Path,
        deadline: float,
    ) -> EnvironmentHandle:
        """Start an isolated task environment and return its data-plane tool handle."""

    @abstractmethod
    async def finish(
        self,
        task: Task,
        *,
        snapshot_id: str,
        archive_dir: Path,
        deadline: float,
    ) -> ArtifactRef:
        """Seal the environment over the control plane and publish its official artifact."""

    @abstractmethod
    async def close(self) -> None:
        """Stop all owned processes and clean up temporary state.

        Must propagate ExecutionUncertain if termination cannot be proved.
        """

    @staticmethod
    def classify_infrastructure_error(exc: Exception) -> str:
        """Return a structured fatal infrastructure error label for LocalTarget."""
        return f"EnvironmentInfrastructureError: {type(exc).__name__}"
