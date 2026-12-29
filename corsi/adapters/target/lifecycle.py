# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generic target post-run lifecycle hooks for final audit requirements and artifacts."""

from collections.abc import Callable
from dataclasses import dataclass

from corsi.adapters.target.games import finish as _game_finish


def _game_applies(directory, result) -> bool:
    return _game_finish.selected_game(directory, result)


def _game_finalize(directory, snapshot_id):
    return _game_finish.showcase(directory, snapshot_id)


@dataclass(frozen=True)
class TargetLifecycleHooks:
    artifact_key: str
    applies: Callable[[object, dict], bool]
    finalize: Callable[[object, str], object]


_REGISTERED_HOOKS = (
    TargetLifecycleHooks(
        artifact_key="game_showcase",
        applies=_game_applies,
        finalize=_game_finalize,
    ),
)


def requires_final_audit(directory, result) -> bool:
    """Return whether any selected target lifecycle hook mandates a final audit."""
    return any(hook.applies(directory, result) for hook in _REGISTERED_HOOKS)


def post_audit_artifacts(directory, snapshot_id, result) -> dict:
    """Generate post-audit artifacts for every applicable target lifecycle hook."""
    artifacts = {}
    for hook in _REGISTERED_HOOKS:
        if hook.applies(directory, result):
            value = hook.finalize(directory, snapshot_id)
            if value is not None:
                artifacts[hook.artifact_key] = value
    return artifacts


__all__ = ["TargetLifecycleHooks", "post_audit_artifacts", "requires_final_audit"]
