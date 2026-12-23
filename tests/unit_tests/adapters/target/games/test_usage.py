"""Observed game model usage keeps missing counters incomplete."""


def test_model_usage_preserves_known_tokens_and_missing_calls():
    from corsi.adapters.target.games.usage import aggregate_calls

    full = aggregate_calls([dict(input_tokens=12, output_tokens=3, calls=1)], expected_calls=1)
    assert full["usage"] == dict(input_tokens=12, output_tokens=3)
    assert full["complete"] and full["call_count"] == 1
    partial = aggregate_calls([dict(input_tokens=12, output_tokens=3)], expected_calls=2)
    assert partial["usage"]["input_tokens"] == 12 and not partial["complete"]
    assert partial["call_count"] is None
    nested = aggregate_calls([dict(model_calls=[dict(usage=dict(prompt_tokens=5, completion_tokens=2))])])
    assert nested["usage"] == dict(input_tokens=5, output_tokens=2)

    full = aggregate_calls([dict(input_tokens=12, output_tokens=3, calls=1)], expected_calls=1)
    assert full["usage"] == dict(input_tokens=12, output_tokens=3)
    assert full["complete"] and full["call_count"] == 1
    partial = aggregate_calls([dict(input_tokens=12, output_tokens=3)], expected_calls=2)
    assert partial["usage"]["input_tokens"] == 12 and not partial["complete"]
    assert partial["call_count"] is None
    nested = aggregate_calls([dict(model_calls=[dict(usage=dict(prompt_tokens=5, completion_tokens=2))])])
    assert nested["usage"] == dict(input_tokens=5, output_tokens=2)
