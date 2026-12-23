"""Optional named Benchmark capabilities for a managed Agent stage."""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict
    output_schema: dict
    version: int = 1


@dataclass(frozen=True)
class ToolContext:
    """Host-owned stage capabilities. The deadline uses the monotonic clock."""

    call_id: str
    workspace: Path
    deadline: float
    record: Callable[[str, object], None]
    candidate: object
    config: dict
    private_directory: Path
    max_bytes: int
    state: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ToolResult:
    status: str
    public: dict


class BenchmarkTool(Protocol):
    spec: ToolSpec

    def invoke(self, arguments: dict, *, context: ToolContext) -> ToolResult:
        ...
