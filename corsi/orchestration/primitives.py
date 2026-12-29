# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Facade re-exporting orthogonal primitive helpers from engine submodules."""

from corsi.orchestration.capabilities import _resolve_direction, deterministic_rng, infer_role
from corsi.orchestration.engine.batch import (
    _is_edit_op_spec,
    run_map_ops,
    run_select_final_on_val,
)
from corsi.orchestration.engine.call_records import (
    _build_call_input_payload,
    _invoke_edit_operator,
    _invoke_read_operator,
    _record_call_identity,
    _resolve_call_attempt_id,
    _save_call_terminal,
)
from corsi.orchestration.engine.compute import (
    _subprocess_read_params,
    run_compute,
    run_compute_steps,
)
from corsi.orchestration.engine.edit import (
    _validate_scope_override,
    run_edit,
    run_edit_steps,
)
from corsi.orchestration.engine.rollout_retain import (
    _check_train_task_ids,
    run_retain,
    run_rollout,
)

__all__ = [
    "_build_call_input_payload",
    "_check_train_task_ids",
    "_invoke_edit_operator",
    "_invoke_read_operator",
    "_is_edit_op_spec",
    "_record_call_identity",
    "_resolve_call_attempt_id",
    "_resolve_direction",
    "_save_call_terminal",
    "_subprocess_read_params",
    "_validate_scope_override",
    "deterministic_rng",
    "infer_role",
    "run_compute",
    "run_compute_steps",
    "run_edit",
    "run_edit_steps",
    "run_map_ops",
    "run_retain",
    "run_rollout",
    "run_select_final_on_val",
]
