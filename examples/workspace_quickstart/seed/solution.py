"""Seed baseline implementation with intentional normalization and dedup gaps."""

import json
import sys


def normalize_records(records: list[dict]) -> dict:
    by_id: dict[str, dict] = {}
    for item in records:
        record_id = str(item.get("id", "")).strip().lower()
        name = str(item.get("name", "")).strip()
        if not record_id or not name:
            continue
        priority = int(item.get("priority", 0))
        by_id[record_id] = {
            "id": record_id,
            "name": name,
            "priority": priority,
            "updated_at": str(item.get("updated_at", "")).strip(),
            "tags": list(item.get("tags") or []),
        }
    ordered = list(by_id.values())
    return {
        "records": ordered,
        "count": len(ordered),
        "total_priority": sum(entry["priority"] for entry in ordered),
    }


def main() -> None:
    payload = json.load(sys.stdin)
    public_input = payload.get("public_input") if isinstance(payload.get("public_input"), dict) else payload
    result = normalize_records(list(public_input.get("records") or []))
    sys.stdout.write(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
