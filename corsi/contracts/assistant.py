# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public records shared by the assistant history and both Lab transports."""

from typing import Any, Literal, TypedDict


class AssistantThread(TypedDict):
    thread_id: str
    project_id: str
    workspace_root: str
    title: str
    active_harness_id: str
    model_connection_id: str | None
    bound_experiment_id: str | None
    experiment_uid: str | None
    latest_run_dir: str | None
    status: Literal["idle", "running_turn", "error"]
    last_seq: int
    created_at: float
    updated_at: float


class ConversationEvent(TypedDict):
    thread_id: str
    seq: int
    kind: Literal[
        "user_message",
        "assistant_message",
        "tool_step",
        "draft_updated",
        "action_proposal",
        "proposal_resolved",
        "harness_switched",
    ]
    turn_id: str
    payload: dict[str, Any]
    created_at: float


class ActionProposal(TypedDict):
    proposal_id: str
    thread_id: str
    seq: int
    revision: int
    action: Literal["run_start", "run_resume", "run_stop"]
    experiment_id: str
    config_sha256: str
    plan_summary: dict[str, Any]
    requires_host_auth_ack: bool
    host_auth_ack_checked: bool
    status: Literal["pending", "executing", "executed", "failed", "rejected", "superseded"]
    result_run_dir: str | None
    failure_reason: str | None
    created_at: float
    resolved_at: float | None


class HandoffBrief(TypedDict):
    experiment_id: str | None
    plan: dict[str, Any]
    run: dict[str, Any]
    recent: list[dict[str, str]]
    proposal: dict[str, str] | None
