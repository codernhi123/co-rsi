# Task Knowledge

## Public Contract

`src/pipeline.py` exports `summarize_logs(lines)` accepting an iterable of structured log lines:

```text
2026-01-01T00:00:00Z level=ERROR service=auth latency_ms=42 msg=timeout
```

It must return a dictionary with exact keys:

- `total_lines`: total non-empty parsed lines (`int`)
- `error_lines`: count of lines where `level == "ERROR"` (`int`)
- `services`: mapping `service -> {"total": int, "errors": int, "p95_latency_ms": int}`
- `slowest_services`: top-3 service names sorted by `(-p95_latency_ms, service)`

For a sorted list `xs` of length `n`, `p95_latency_ms` is `xs[min(n - 1, (95 * n - 1) // 100)]`.

## Metrics

- `correctness` (maximize, hard constraint): `1.0` when output exactly matches the reference oracle, else `0.0`.
- `peak_kb` (minimize): `tracemalloc` peak memory during `summarize_logs`.
- `elapsed_ms` (minimize): wall-clock duration in milliseconds.
- `score` (primary, maximize): `0.0` if `correctness < 1.0`, otherwise `1 / (1 + 0.6 * (peak_kb / ref_kb) + 0.4 * (elapsed_ms / ref_ms))`.
