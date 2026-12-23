"""Deterministic offline task provider and grader for workspace_quickstart."""

from __future__ import annotations

import json
import sys

_CASES = [
    {
        "task_id": "train-01-basic",
        "split": "train",
        "records": [
            {"id": "u-2", "name": "Bob", "priority": 5, "updated_at": "2026-01-01", "tags": ["core"]},
            {"id": "u-1", "name": "Alice", "priority": 5, "updated_at": "2026-01-02", "tags": ["ops"]},
        ],
    },
    {
        "task_id": "train-02-whitespace-and-tags",
        "split": "train",
        "records": [
            {
                "id": "  ITEM-A ",
                "name": "  Alpha   Service  ",
                "priority": "4",
                "updated_at": " 2026-02-01 ",
                "tags": [" Beta ", "alpha", "", "ALPHA"],
            },
        ],
    },
    {
        "task_id": "train-03-inactive-filter",
        "split": "train",
        "records": [
            {"id": "a1", "name": "Valid", "priority": 3, "updated_at": "2026-03-01", "tags": ["Ok"], "active": True},
            {"id": "a2", "name": "Disabled", "priority": 9, "updated_at": "2026-03-05", "tags": ["old"], "active": False},
            {"id": "   ", "name": "MissingId", "priority": 1, "updated_at": "2026-03-02", "tags": []},
        ],
    },
    {
        "task_id": "train-04-dedup-priority-and-tag-union",
        "split": "train",
        "records": [
            {"id": "svc-1", "name": "New   Name", "priority": 8, "updated_at": "2026-04-02", "tags": ["B", "a"]},
            {"id": "svc-1", "name": "Old Name", "priority": 3, "updated_at": "2026-04-10", "tags": ["c", "a"]},
        ],
    },
    {
        "task_id": "val-01-tiebreak-date-and-id",
        "split": "val",
        "records": [
            {"id": "n-2", "name": "Second", "priority": 10, "updated_at": "2026-05-01", "tags": ["Z"]},
            {"id": "N-1", "name": "Stale", "priority": 10, "updated_at": "2026-05-01", "tags": ["x"]},
            {"id": "n-1", "name": "Fresh", "priority": 10, "updated_at": "2026-05-09", "tags": ["Y", "  "]},
        ],
    },
    {
        "task_id": "val-02-empty-and-inactive-only",
        "split": "val",
        "records": [
            {"id": "x1", "name": "   ", "priority": 2, "updated_at": "2026-01-01", "tags": ["t"]},
            {"id": "x2", "name": "Drop", "priority": 7, "updated_at": "2026-01-02", "active": False},
        ],
    },
    {
        "task_id": "test-01-mixed-normalization",
        "split": "test",
        "records": [
            {"id": " R-10 ", "name": "Edge  Node", "priority": 2, "updated_at": "2026-06-01", "tags": ["EU", ""]},
            {"id": "r-10", "name": "Edge Node v2", "priority": 6, "updated_at": "2026-06-01", "tags": ["us", "eu"]},
            {"id": "r-02", "name": "Core\t\tAPI", "priority": 6, "updated_at": "2026-06-03", "tags": ["Api"]},
            {"id": "r-99", "name": "Off", "priority": 50, "updated_at": "2026-06-04", "active": False},
        ],
    },
    {
        "task_id": "test-02-negative-and-zero-priority",
        "split": "test",
        "records": [
            {"id": "k-b", "name": "Beta", "priority": 0, "updated_at": "2026-07-01", "tags": ["b"]},
            {"id": "K-A", "name": "Alpha", "priority": -1, "updated_at": "2026-07-02", "tags": ["A"]},
            {"id": "k-a", "name": "Alpha   Final", "priority": 0, "updated_at": "2026-07-01", "tags": ["C"]},
        ],
    },
]


def _expected(records: list[dict]) -> dict:
    winners: dict[str, tuple[tuple[int, str], dict]] = {}
    tag_sets: dict[str, set[str]] = {}
    for raw in records:
        if raw.get("active") is False:
            continue
        record_id = str(raw.get("id", "")).strip().lower()
        name = " ".join(str(raw.get("name", "")).split())
        if not record_id or not name:
            continue
        priority = int(raw.get("priority", 0))
        updated_at = str(raw.get("updated_at", "")).strip()
        cleaned_tags = {str(tag).strip().lower() for tag in (raw.get("tags") or []) if str(tag).strip()}
        tag_sets.setdefault(record_id, set()).update(cleaned_tags)
        rank = (priority, updated_at)
        entry = {
            "id": record_id,
            "name": name,
            "priority": priority,
            "updated_at": updated_at,
        }
        prev = winners.get(record_id)
        if prev is None or rank > prev[0]:
            winners[record_id] = (rank, entry)

    merged = [
        {**entry, "tags": sorted(tag_sets.get(record_id, ()))}
        for record_id, (_, entry) in winners.items()
    ]
    merged.sort(key=lambda item: (-item["priority"], item["id"]))
    return {
        "records": merged,
        "count": len(merged),
        "total_priority": sum(item["priority"] for item in merged),
    }


def _cmd_prepare() -> None:
    tasks = [
        {
            "task_id": case["task_id"],
            "split": case["split"],
            "public_input": {"records": case["records"]},
            "reference": _expected(case["records"]),
        }
        for case in _CASES
    ]
    sys.stdout.write(json.dumps({"tasks": tasks}, ensure_ascii=False))


def _cmd_grade() -> None:
    payload = json.load(sys.stdin)
    expected = payload["reference"]
    result = payload.get("result") or {}
    if result.get("status") != "completed":
        sys.stdout.write(json.dumps({"scores": {"score": 0.0}, "feedback": "Candidate command failed."}))
        return
    raw_output = result.get("output")
    try:
        actual = json.loads(raw_output) if isinstance(raw_output, str) else raw_output
    except ValueError as exc:
        sys.stdout.write(json.dumps({"scores": {"score": 0.0}, "feedback": f"Invalid JSON output: {exc}"}))
        return
    if not isinstance(actual, dict):
        sys.stdout.write(json.dumps({"scores": {"score": 0.0}, "feedback": "Output must be a JSON object."}))
        return

    checks = 0
    total_checks = 4
    reasons: list[str] = []

    if actual.get("count") == expected["count"]:
        checks += 1
    else:
        reasons.append(f"count mismatch: got {actual.get('count')!r}, expected {expected['count']!r}")

    if actual.get("total_priority") == expected["total_priority"]:
        checks += 1
    else:
        reasons.append(
            f"total_priority mismatch: got {actual.get('total_priority')!r}, expected {expected['total_priority']!r}"
        )

    actual_records = actual.get("records") if isinstance(actual.get("records"), list) else []
    actual_ids = [item.get("id") for item in actual_records if isinstance(item, dict)]
    expected_ids = [item["id"] for item in expected["records"]]
    if actual_ids == expected_ids:
        checks += 1
    else:
        reasons.append(f"ordered ids mismatch: got {actual_ids!r}, expected {expected_ids!r}")

    if actual_records == expected["records"]:
        checks += 1
    else:
        reasons.append("normalized record fields or merged tags differ from reference")

    score = checks / total_checks
    feedback = "All checks passed." if not reasons else "; ".join(reasons)
    sys.stdout.write(json.dumps({"scores": {"score": score}, "feedback": feedback}, ensure_ascii=False))


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in ("prepare", "grade"):
        raise SystemExit("Usage: benchmark.py <prepare|grade>")
    if sys.argv[1] == "prepare":
        _cmd_prepare()
    else:
        _cmd_grade()


if __name__ == "__main__":
    main()
