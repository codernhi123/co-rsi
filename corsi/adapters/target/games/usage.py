"""Aggregate observed per-call usage; missing usage stays incomplete."""


def aggregate_calls(usages, *, expected_calls=None):
    incoming = outgoing = calls = 0
    complete = True
    for value in usages:
        if not isinstance(value, dict):
            complete = False
            continue
        if isinstance(value.get("model_calls"), list):
            nested = aggregate_calls(
                [call.get("usage", call) if isinstance(call, dict) else None for call in value["model_calls"]]
            )
            incoming += nested["usage"]["input_tokens"]
            outgoing += nested["usage"]["output_tokens"]
            calls += nested["call_count"] or 0
            complete = (
                complete
                and nested["complete"]
                and bool(value["model_calls"])
                and value.get("complete", True) is True
                and not value.get("usage_unknown")
            )
            continue
        a = value.get("input_tokens", value.get("prompt_tokens"))
        b = value.get("output_tokens", value.get("completion_tokens"))
        valid = type(a) is int and a >= 0 and type(b) is int and b >= 0
        incoming += a if type(a) is int and a >= 0 else 0
        outgoing += b if type(b) is int and b >= 0 else 0
        count = value.get("calls", value.get("llm_calls", 1))
        calls += count if type(count) is int and count >= 0 else 0
        complete = complete and valid and value.get("complete", True) is True and not value.get("usage_unknown")
    if expected_calls is not None:
        complete = complete and len(usages) == expected_calls
    return dict(
        usage=dict(input_tokens=incoming, output_tokens=outgoing),
        complete=complete,
        call_count=calls if complete else None,
        granularity="aggregate",
    )
