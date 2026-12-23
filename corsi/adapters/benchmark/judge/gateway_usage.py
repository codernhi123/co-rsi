"""Convert a settled trusted gateway audit to per-request grading receipts."""


def receipts(audit, *, scope_id, provider):
    if not isinstance(audit, dict) or not isinstance(audit.get("records"), list):
        raise ValueError("Settled gateway audit and scope required")
    if not isinstance(scope_id, str) or not scope_id:
        raise ValueError("Settled gateway audit and scope required")
    if not isinstance(provider, str):
        raise ValueError("Settled gateway audit and scope required")
    if len(audit["records"]) > 30:
        raise ValueError("At most 30 gateway requests per composite receipt")
    parts = []
    for i, row in enumerate(audit["records"]):
        if not isinstance(row, dict):
            raise ValueError("Invalid gateway record")
        raw = row.get("usage")
        raw = raw if isinstance(raw, dict) else {}
        usage = {}
        for src, dst in [("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")]:
            if (isinstance(raw.get(src), int) and not isinstance(raw.get(src), bool)) and raw[src] >= 0:
                usage[dst] = raw[src]
        complete = len(usage) == 2
        if "total_tokens" in raw:
            complete &= (isinstance(raw["total_tokens"], int) and not isinstance(raw["total_tokens"], bool)) and raw[
                "total_tokens"
            ] == sum(usage.values())
        parts.append(
            dict(
                id="request-" + str(i),
                metering="gateway",
                receipt=dict(
                    provider=provider,
                    model=str(row.get("model", "")),
                    scope_id=scope_id,
                    granularity="detail",
                    call_count=1,
                    usage=usage,
                    complete=complete,
                ),
            )
        )
    if audit.get("settlement_complete") is not True or not parts:
        parts.append(
            dict(
                id="settlement",
                metering="gateway",
                receipt=dict(
                    provider=provider,
                    model="",
                    scope_id=scope_id,
                    granularity="detail",
                    call_count=None,
                    complete=False,
                ),
            )
        )
    return dict(components=parts)
