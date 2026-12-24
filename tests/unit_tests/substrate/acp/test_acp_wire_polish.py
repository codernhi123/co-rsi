# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for ACP status/usage event normalization and wire-log redaction exemptions."""

from __future__ import annotations

import json
from typing import Any

import pytest

from corsi.contracts.acp import AgentEvent
from corsi.substrate.acp.jsonrpc import normalize_session_update
from corsi.substrate.acp.stdio import WireLogger, _is_secret_key

_EXACT_USAGE_KEYS = (
    "inputTokens",
    "outputTokens",
    "totalTokens",
    "cachedReadTokens",
    "cachedWriteTokens",
    "thoughtTokens",
    "reasoningTokens",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cached_tokens",
    "cache_tokens",
    "prompt_tokens",
    "completion_tokens",
    "max_tokens",
)

_CREDENTIAL_KEYS = (
    "token",
    "access_token",
    "auth_token",
    "api_key",
    "apikey",
    "authorization",
    "password",
    "secret",
    "credential",
)


@pytest.mark.unit
def test_normalize_session_update_maps_usage_and_status_events():
    usage_ev = normalize_session_update(
        {"update": {"sessionUpdate": "usage_update", "inputTokens": 120, "outputTokens": 30}},
        step_id="step-1",
        timestamp=1.0,
    )
    assert isinstance(usage_ev, AgentEvent)
    assert usage_ev.kind == "usage"
    assert usage_ev.payload["inputTokens"] == 120

    status_ev = normalize_session_update(
        {"update": {"sessionUpdate": "session_info_update", "title": "Working"}},
        step_id="step-2",
        timestamp=2.0,
    )
    assert status_ev.kind == "status"
    assert status_ev.payload["title"] == "Working"

    unknown_ev = normalize_session_update(
        {"update": {"sessionUpdate": "future_unknown_kind"}},
        step_id="step-3",
        timestamp=3.0,
    )
    assert unknown_ev.kind == "warning"


@pytest.mark.unit
def test_wire_logger_preserves_usage_metric_keys_and_redacts_credentials(tmp_path):
    for key in _EXACT_USAGE_KEYS:
        assert not _is_secret_key(key), f"Expected usage key to be exempt: {key}"
        assert not _is_secret_key(key.upper()), f"Expected uppercased usage key to be exempt: {key.upper()}"

    for key in _CREDENTIAL_KEYS:
        assert _is_secret_key(key), f"Expected credential key to be redacted: {key}"

    payload: dict[str, Any] = {
        "usage": {key: idx + 1 for idx, key in enumerate(_EXACT_USAGE_KEYS)},
        "creds": {key: f"secret-value-{idx}" for idx, key in enumerate(_CREDENTIAL_KEYS)},
        "env": [
            {"name": "API_KEY", "value": "sk-must-redact"},
            {"name": "inputTokens", "value": "999"},
        ],
    }
    log_path = tmp_path / "wire.jsonl"
    logger = WireLogger(log_path)
    logger.log("in", payload)
    logger.close()

    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    logged = records[0]["payload"]
    for idx, key in enumerate(_EXACT_USAGE_KEYS):
        assert logged["usage"][key] == idx + 1
    for idx, key in enumerate(_CREDENTIAL_KEYS):
        assert logged["creds"][key] == "***REDACTED***"
        assert f"secret-value-{idx}" not in log_path.read_text(encoding="utf-8")
    assert logged["env"][0]["value"] == "***REDACTED***"
    assert logged["env"][1]["value"] == "999"
