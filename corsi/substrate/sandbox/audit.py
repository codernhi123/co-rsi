# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Recover trusted gateway evidence independently of resource cleanup."""

import json
import re
from pathlib import Path

from .payload import decode_files


def recovered_rate_limits(records, *, require_endpoint=False):
    """Return rejected attempt indexes only for a matching, metered native retry."""
    from corsi.substrate.metering.external_usage import collect_usage, usage_is_complete

    recovered = set()
    success = None
    for index in reversed(range(len(records))):
        row = records[index]
        request = row.get("request_audit") or {}
        if not isinstance(request, dict):
            return set()
        endpoint = request.get("upstream_endpoint_sha256")
        # Older native retries predate route digests. Interactive retries must prove the route.
        if require_endpoint and not (isinstance(endpoint, str) and re.fullmatch(r"[0-9a-f]{64}", endpoint)):
            success = None
            continue
        identity = (
            row.get("model"),
            request.get("messages_sha256"),
            request.get("tool_count"),
            endpoint,
        )
        if row.get("retryable_rate_limit") is True and row.get("status_code") == 429:
            if success == identity and row.get("error") == "Model HTTP 429":
                recovered.add(index)
            else:
                success = None
            continue
        success = None
        if not identity[0] or not identity[1] or row.get("error"):
            continue
        if row.get("status_code") != 200 or row.get("finish_reason") not in ("stop", "tool_calls"):
            continue
        if usage_is_complete(collect_usage([row])):
            success = identity
    return recovered


def verified_rate_limit_recovery(trace, usage, *, require_endpoint=False):
    """Only a rejected request followed by a metered retry may lack a receipt."""
    from dataclasses import asdict

    from corsi.substrate.metering.external_usage import collect_usage, usage_is_complete

    if not isinstance(trace, list) or not all(isinstance(row, dict) for row in trace):
        return False
    audits = [row for row in trace if row.get("type") == "trusted_model_gateway"]
    if len(audits) != 1 or audits[0].get("violations") != []:
        return False
    records = audits[0].get("records")
    if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
        return False
    observed = collect_usage(records)
    # The Broker measures end-to-end latency separately from provider token receipts.
    counters = asdict(observed)
    counters.pop("latency_ms")
    if not observed.missing_usage_calls or not isinstance(usage, dict):
        return False
    if any(usage.get(key) != value for key, value in counters.items()):
        return False
    retried = recovered_rate_limits(records, require_endpoint=require_endpoint)
    missing = {index for index in retried if records[index].get("usage") is None}
    return (
        len(missing) == observed.missing_usage_calls
        and all(not row.get("error") or i in retried for i, row in enumerate(records))
        and usage_is_complete(collect_usage([row for i, row in enumerate(records) if i not in missing]))
    )


def decode_audit(observation):
    result = observation.get("result") or {}
    encoded = result.get("audit") or observation.get("interrupted_audit")
    if encoded is None:
        if observation.get("audit_missing"):
            return None
        raise ValueError("Broker did not provide audit evidence or declare it missing")
    audit = json.loads(decode_files(encoded)["corsi-gateway-audit.json"])
    if not isinstance(audit, dict) or not isinstance(audit.get("records"), list):
        raise ValueError("Invalid gateway audit")
    if any(not isinstance(row, dict) for row in audit["records"]):
        raise ValueError("Invalid gateway audit record")
    return audit


def saved_audits(directory):
    result = []
    for path in sorted(Path(directory).glob("*.json")):
        record = json.loads(path.read_text())
        if not record.get("cleanup_confirmed") or not record.get("audit_saved"):
            raise ValueError("Sandbox cleanup or audit recovery is incomplete")
        scope = {key: record[key] for key in ("run_id", "execution_id", "audit")}
        if record.get("not_admitted") is True:
            scope["not_admitted"] = True
        result.append(scope)
    return result


def audit_records(audits):
    for scope in audits:
        if scope["audit"] is None:
            yield dict(usage=None, audit_missing=True)
        else:
            yield from scope["audit"]["records"]


def observed_model(records, default):
    names = {row["model"] for row in records if row.get("model")}
    if len(names) == 1:
        return next(iter(names))
    return "" if names else default


def _is_counter(number):
    # A wire counter is an exact integer, so booleans and subclasses are invalid.
    return type(number) is int and number >= 0


def role_usage(records):
    """Summarize the trusted physical requests without counting them a second time."""
    groups = {}
    routed = False
    for row in records:
        role = row.get("model_role")
        if isinstance(role, str):
            groups.setdefault(role, []).append(row)
            policy = row.get("request_policy", {})
            routed |= "upstream" in policy or "temperature" in policy
    result = {}
    for role, rows in groups.items():
        counts = {}
        for source, target in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
            values = ((row.get("usage") or {}).get(source) for row in rows)
            known = [value for value in values if _is_counter(value)]
            counts[target] = sum(known) if known else None
        result[role] = dict(
            call_count=len(rows),
            complete=all(
                all(_is_counter((row.get("usage") or {}).get(key)) for key in ("prompt_tokens", "completion_tokens"))
                for row in rows
            ),
            **counts,
        )
        model = observed_model(rows, "") if routed else ""
        if model:
            result[role]["model"] = model
    return result


def valid_role_usage(value):
    """Validate optional aggregate attribution before persisting it."""

    if not isinstance(value, dict) or len(value) > 33:
        return False
    fields = {"call_count", "complete", "input_tokens", "output_tokens"}
    for role, row in value.items():
        if not isinstance(role, str) or not 0 < len(role) <= 64:
            return False
        if not isinstance(row, dict) or not fields <= row.keys() <= fields | {"model"}:
            return False
        if "model" in row and (not isinstance(row["model"], str) or not row["model"]):
            return False
        if not _is_counter(row["call_count"]) or not isinstance(row["complete"], bool):
            return False
        for key in ("input_tokens", "output_tokens"):
            if not _is_counter(row[key]) and (row["complete"] or row[key] is not None):
                return False
    return True


def role_totals(roles):
    """Sum known values across roles and preserve unknown counters."""
    result = {}
    for key in ("input_tokens", "output_tokens"):
        known = [row[key] for row in roles.values() if row[key] is not None]
        result[key] = sum(known) if known else None
    return result


def aggregate_usage(audits, *, provider, model):
    """Keep known counters on failed Target calls; missing evidence stays unknown."""
    rows = list(audit_records(audits))
    counters = (
        ("prompt_tokens", []),
        ("completion_tokens", []),
    )
    complete = True
    for row in rows:
        raw = row.get("usage") or {}
        for source, values in counters:
            value = raw.get(source)
            if _is_counter(value):
                values.append(value)
            else:
                complete = False
    (_, input_values), (_, output_values) = counters
    roles = role_usage(rows)
    return dict(
        provider=provider,
        model=observed_model(rows, model),
        usage=dict(
            input_tokens=sum(input_values) if input_values or not rows else None,
            output_tokens=sum(output_values) if output_values or not rows else None,
        ),
        complete=complete,
        granularity="aggregate",
        call_count=None if any(row.get("audit_missing") for row in rows) else len(rows),
        **({"role_usage": roles} if roles else {}),
    )
