# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read observed WorkSwarm session usage without estimating tokens from prompts."""

SESSION_ID = r"(?:[0-9a-fA-F]{32}|[0-9a-fA-F-]{36}|process_cli_[0-9a-f]{8,16}_[0-9a-f]{12})"


def observed_session(log, requested):
    """Resolve a freshly allocated native session from its correlated JSONL run."""
    import json
    import re

    if not log.is_file():
        return requested
    with log.open(encoding="utf8", errors="replace") as stream:
        remaining = 1048576
        while remaining > 0:
            line = stream.readline(min(65537, remaining))
            if not line:
                break
            remaining -= len(line)
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            session = event.get("session_id")
            if (
                event.get("schema_version") == "0.1"
                and event.get("type") in ("event", "result")
                and event.get("request_id") == requested
            ):
                if isinstance(session, str) and re.fullmatch(SESSION_ID, session):
                    return session
    return requested


def session_usage(session_id, home, call_id):
    """Read this session's deduplicated ledger; missing provider usage stays unknown.

    This is backend telemetry, not a billing statement. Database request IDs are
    primary keys; context-window estimates and repeated log lines are excluded.
    """
    import re
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    if not re.fullmatch(SESSION_ID, session_id):
        raise ValueError("Invalid native session ID")
    path = Path(home) / ".jiuwenswarm/agent/sessions" / session_id / "session_token_usage.sqlite3"
    result = dict(
        native_session_id=session_id,
        sequence=0,
        call_id=call_id,
        input_tokens=0,
        output_tokens=0,
        total_tokens=0,
        calls=0,
        complete=False,
        source="agentic_session_sqlite",
        missing_usage_calls=0,
    )
    if not path.is_file() or path.is_symlink():
        return result
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as database:
            rows = database.execute(
                "SELECT request_id, category, input_tokens, output_tokens FROM usage_events"
            ).fetchall()
    except sqlite3.Error:
        return result
    seen = set()
    for request, _category, incoming, outgoing in rows:
        if request in seen:
            continue
        seen.add(request)
        if any(type(n) is not int or n < 0 for n in (incoming, outgoing)):
            result["missing_usage_calls"] += 1
            continue
        result["input_tokens"] += incoming
        result["output_tokens"] += outgoing
        result["calls"] += 1
    result["total_tokens"] = result["input_tokens"] + result["output_tokens"]
    result["complete"] = bool(rows) and not result["missing_usage_calls"]
    return result
