# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration schema and validation for Dynamic Cheatsheet (DC-Cumulative)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from corsi.substrate.configuration import ConfigurationError, fields, integer, text

DEFAULT_CHEATSHEET_PATH = "prompts/cheatsheet.md"
DEFAULT_CHEATSHEET_HEADER = "## Cheatsheet"
DC_START_MARKER = "<!-- DC_CHEATSHEET_START -->"
DC_END_MARKER = "<!-- DC_CHEATSHEET_END -->"

DEFAULTS: dict[str, Any] = {
    "max_epochs": 1,
    "shuffle": False,
    "max_num_rounds": 1,
    "storage_mode": "auto",
    "cheatsheet_header": DEFAULT_CHEATSHEET_HEADER,
    "initial_cheatsheet": "(empty)",
    "val_every_n_steps": None,
    "select_best_val": False,
    "max_sheet_chars": 16000,
    "max_evidence_chars": 24000,
    "max_trace_chars": 4000,
    "max_parse_retries": 1,
    "seed": None,
}

_ALLOWED_STORAGE_MODES = frozenset(("auto", "standalone", "inline_block"))


def _boolean(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigurationError(name, "Expected a boolean")
    return value


def normalize_config(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize Dynamic Cheatsheet orchestrator configuration."""
    cfg = fields(dict(raw or {}), DEFAULTS)
    integer(cfg.get("max_epochs"), "max_epochs", 1)
    cfg["shuffle"] = _boolean(cfg.get("shuffle"), "shuffle")
    integer(cfg.get("max_num_rounds"), "max_num_rounds", 1)

    mode = cfg.get("storage_mode")
    if mode not in _ALLOWED_STORAGE_MODES:
        allowed = ", ".join(sorted(_ALLOWED_STORAGE_MODES))
        raise ConfigurationError("storage_mode", f"Expected one of: {allowed}")

    text(cfg.get("cheatsheet_header"), "cheatsheet_header")
    if not isinstance(cfg.get("initial_cheatsheet"), str):
        raise ConfigurationError("initial_cheatsheet", "Expected a string")

    val_every = cfg.get("val_every_n_steps")
    if val_every is not None:
        integer(val_every, "val_every_n_steps", 1)
    cfg["select_best_val"] = _boolean(cfg.get("select_best_val"), "select_best_val")

    integer(cfg.get("max_sheet_chars"), "max_sheet_chars", 64)
    integer(cfg.get("max_evidence_chars"), "max_evidence_chars", 512)
    integer(cfg.get("max_trace_chars"), "max_trace_chars", 200)
    integer(cfg.get("max_parse_retries"), "max_parse_retries", 0)

    seed = cfg.get("seed")
    if seed is not None:
        integer(seed, "seed", 0)
    return cfg


def validate_scope(config: Mapping[str, Any], scope: Mapping[str, Any]) -> None:
    """Validate that Dynamic Cheatsheet edits exactly one prompt file."""
    editable = list(scope.get("editable") or ())
    if len(editable) != 1 or not isinstance(editable[0], str) or not editable[0].strip():
        raise ConfigurationError("scope.editable", "Dynamic Cheatsheet requires exactly one editable prompt file")


def prepare(config, *, tasks, evaluation_options, **requirements):
    """Validate orchestrator config, Train/Val splits, and repetition contract."""
    normalized = normalize_config(config)
    splits = {getattr(task, "split", None) for task in tasks}
    if not {"train", "val"} <= splits:
        raise ConfigurationError("evaluation", "Dynamic Cheatsheet requires nonempty Train and Validation splits")
    if evaluation_options.get("repetitions", 1) != 1:
        raise ConfigurationError("evaluation.repetitions", "Dynamic Cheatsheet requires repetitions=1")
    identity = dict(normalized)
    identity.pop("seed", None)
    return normalized, {"dynamic_cheatsheet": identity}, False
