# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""State packages, import context, and import plans shared by algorithms."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol


class IncompatibleCheckpoint(ValueError):
    """The saved state cannot be inherited under the target experiment."""


class UnsupportedStateVersion(ValueError):
    """The algorithm state version has no reader."""

    def __init__(self, version):
        super().__init__(f"Unsupported algorithm state version: {version}")
        self.version = version


@dataclass(frozen=True)
class SavedState:
    payload: dict
    snapshots: tuple[str, ...] = ()
    evaluations: tuple[str, ...] = ()


@dataclass(frozen=True)
class ImportContext:
    source_config: Mapping
    target_config: Mapping
    scoring_context_changed: bool
    valid_validation_scores: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class ImportPlan:
    reevaluate: tuple[str, ...] = ()


class AlgorithmCheckpoint(Protocol):
    state_version: int

    def dump(self, state, *, index=0, baseline="baseline") -> SavedState:
        raise NotImplementedError(self.state_version)

    def load(self, payload: dict, version: int) -> object:
        raise NotImplementedError(self.state_version)

    def plan_import(self, state, context: ImportContext) -> ImportPlan:
        raise NotImplementedError(self.state_version)
