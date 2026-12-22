# Artifact Optimization Playbook

## Workflow

1. Read `context/KNOWLEDGE.md` and `src/pipeline.py` carefully before editing.
2. Identify the largest memory allocation and per-line CPU overhead first.
3. Make one focused, verifiable change at a time and preserve exact output semantics.

## Checklist

- Keep `summarize_logs(lines)` strictly compatible with the required schema.
- Avoid holding redundant full copies of raw or parsed log lines in memory.
- Avoid repeating expensive parsing or sorting work inside inner loops.
