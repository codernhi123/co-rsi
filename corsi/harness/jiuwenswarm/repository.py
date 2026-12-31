# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Candidate instructions and local ACP session receipts for repository tasks."""

import json
from pathlib import Path

from corsi.harness.jiuwenswarm import load_agent_resources, validate_agent
from corsi.harness.jiuwenswarm.task_policy import (
    AGENT_DECLARATION,
    WORKSPACE_SKILL_INSTRUCTION_BYTES,
    WORKSPACE_TOOLS,
    skill_path,
    system_prompt_path,
)
from corsi.substrate.metering.external_usage import reported_token_counts
from corsi.substrate.storage._archive_storage import open_regular, read_regular


def repository_prompt(resources, prompt, checkout):
    instructions = []
    if resources is not None:
        root = Path(resources)
        _, skills = load_agent_resources(root, WORKSPACE_TOOLS)
        selection = (
            validate_agent(read_regular(root, AGENT_DECLARATION)) if (root / AGENT_DECLARATION).is_file() else {}
        )
        instructions.append(read_regular(root, system_prompt_path(selection)).decode())
        for name in skills:
            data = read_regular(root, skill_path(name))
            if len(data) > WORKSPACE_SKILL_INSTRUCTION_BYTES:
                raise ValueError("Repository skill exceeds the instruction budget")
            instructions.append(data.decode())
    instructions.extend(
        [
            f"Work only in the local checkout at {checkout}. Do not fetch online solutions. "
            "Use read_text_file and write_text_file with checkout-relative paths for all file reads and edits. "
            "Write the complete updated file, preserving unrelated changes. Only edits on disk are graded. "
            "These ACP tools replace read_file, edit_file and write_file. No terminal is available.",
            prompt,
        ]
    )
    return "\n\n".join(instructions)


def _request_usage(directory, *, turn_limited):
    summary = None
    starts = ends = 0
    terminal = None
    request_ids = set()
    with open_regular(directory, "history.jsonl") as stream:
        for line in stream:
            row = json.loads(line)
            event = row.get("event_type")
            if event not in (
                "chat.llm_call_start",
                "chat.llm_call_end",
                "chat.usage_summary",
                "chat.request_completed",
            ):
                continue
            request_ids.add(row.get("request_id"))
            if event == "chat.usage_summary":
                if summary is not None:
                    return None
                summary = row.get("usage")
            elif event == "chat.request_completed":
                if terminal is not None:
                    return None
                terminal = row.get("status")
            elif event == "chat.llm_call_start":
                starts += 1
            else:
                ends += 1
    if terminal != "success" and not (turn_limited and terminal == "cancelled"):
        return None
    if starts != ends or not starts:
        return None
    if len(request_ids) != 1 or not all(request_ids) or not isinstance(summary, dict):
        return None
    keys = ("input_tokens", "output_tokens", "total_tokens")
    if not all(key in summary for key in keys) or reported_token_counts(summary) is None:
        return None
    return dict({key: summary[key] for key in keys}, model_calls=starts)


def session_usage(home, session_id, checkout, *, turn_limited=False):
    """Only accept one completed prompt bound to this ACP session and private checkout."""
    sessions = Path(home) / "agent" / "sessions"
    try:
        matches = []
        for directory in sessions.iterdir():
            if not directory.is_dir() or directory.is_symlink() or not (directory / "metadata.json").is_file():
                continue
            metadata = json.loads(read_regular(directory, "metadata.json"))
            channel = metadata.get("channel_metadata") or {}
            raw_cwd = channel.get("cwd")
            if not isinstance(raw_cwd, str) or not raw_cwd:
                continue
            if (
                channel.get("acp_original_session_id") == session_id
                and Path(raw_cwd).resolve() == Path(checkout).resolve()
            ):
                matches.append(directory)
        if len(matches) == 1:
            return _request_usage(matches[0], turn_limited=turn_limited)
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    return None
