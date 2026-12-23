# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate metered native Worker responses before operator-specific parsing."""

from corsi.contracts.validation import InvalidOperatorOutput


def _gateway_failure(audit, reasons):
    if not isinstance(audit, dict) or not isinstance(audit.get("records"), list):
        return []
    statuses = []
    for record in audit["records"]:
        if not isinstance(record, dict):
            continue
        status = record.get("status_code")
        if type(status) is int and 400 <= status <= 599 and record.get("error") == f"Model HTTP {status}":
            statuses.append(status)
    details = [f"upstream model HTTP {status}" for status in dict.fromkeys(statuses)]
    if audit.get("violations") and any(
        "403" in str(reason) and "Trusted model policy rejected request" in str(reason) for reason in reasons
    ):
        details.append("local model gateway HTTP 403 rejected a request")
    return details


def checked_response(result, *, operation=None):
    if not isinstance(result, dict):
        raise InvalidOperatorOutput("Invalid resource Worker response")
    records = result.get("records", [])
    if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
        raise InvalidOperatorOutput("Invalid resource Worker records")
    errors = [row["error"] for row in records if row.get("error")]
    if result.get("error") or errors:
        reasons = errors or [result["error"]]
        details = _gateway_failure(result.get("upstream_gateway"), reasons)
        raise InvalidOperatorOutput("Resource Worker failed: " + "; ".join([*details, *map(str, reasons)])[:1000])
    if any(
        row.get("execution_completed") is False or (operation == "edit" and row.get("committed") is False)
        for row in records
    ):
        raise InvalidOperatorOutput("Resource Worker failed: incomplete execution record")
    usage = result.get("agent_usage")
    if not isinstance(usage, dict) or usage.get("complete") is not True:
        raise InvalidOperatorOutput("Resource Worker usage incomplete")
    if not isinstance(result.get("output"), str):
        raise InvalidOperatorOutput("Resource Worker did not return text")
    return result
