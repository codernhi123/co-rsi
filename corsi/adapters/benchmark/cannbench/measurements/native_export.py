"""Stdlib-only bounded native CSV projection; no tensors, paths or trace args."""

import csv
import hashlib
import json
import math
import re
import sys
import tarfile
from pathlib import Path


def target_aliases(names):
    """Accept a native display name only when the measured roster binds it uniquely."""
    candidates = {}
    for name in names:
        candidates.setdefault(name, set()).add(name)
        # msopprof drops the Itanium global function's template/type suffix.
        # Decode its length-prefixed identifier; never match by substring/prefix.
        match = re.fullmatch(r"_Z([1-9][0-9]*)(.+)", name)
        if match:
            size = int(match.group(1))
            tail = match.group(2)
            display = tail[:size]
            if size < len(tail) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", display):
                candidates.setdefault(display, set()).add(name)
    return {alias: next(iter(targets)) for alias, targets in candidates.items() if len(targets) == 1}


def project(root, names):
    root = Path(root)
    tables, files, timeline = [], [], []
    truncated = False
    bindings = {}
    aliases = target_aliases(names)
    # Native msopprof binds per-core sibling tables through OpBasicInfo rather
    # than repeating the kernel name in every row. Require one unambiguous
    # target-only identity table before accepting these tables or warp traces.
    for basic in root.rglob("OpBasicInfo.csv"):
        if basic.is_symlink() or basic.stat().st_size > 65536:
            continue
        with basic.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        found = {aliases.get(r.get("Op Name", "").strip()) for r in rows}
        if len(found) == 1 and found.issubset(set(names)):
            bindings[basic.parent] = next(iter(found))
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        if len(files) >= 2048:
            truncated = True
            break
        size = path.stat().st_size
        relative = path.relative_to(root).as_posix()
        files.append(
            dict(
                path=relative,
                size=size,
                sha256=hashlib.sha256(path.read_bytes()).hexdigest() if size <= 16 * 1024 * 1024 else None,
            )
        )
        bound = bindings.get(path.parent)
        if path.suffix.lower() == ".json" and size <= 16 * 1024 * 1024 and len(timeline) < 1024:
            try:
                trace = json.loads(path.read_text(encoding="utf-8"))
                events = trace.get("traceEvents", []) if isinstance(trace, dict) else trace
                if isinstance(events, list):
                    for event in events:
                        if not isinstance(event, dict) or event.get("ph") != "X":
                            continue
                        if event.get("name") not in aliases and not (
                            bound
                            and isinstance(event.get("name"), str)
                            and re.fullmatch(r"[A-Za-z0-9_ .:+<>,()-]{1,160}", event["name"])
                        ):
                            continue
                        start, duration = float(event.get("ts")), float(event.get("dur"))
                        if math.isfinite(start) and math.isfinite(duration) and duration >= 0:
                            item = dict(
                                kernel=bound or aliases[event["name"]],
                                event=event["name"],
                                start_us=start,
                                duration_us=duration,
                                file=relative,
                            )
                            args = event.get("args", {})
                            if isinstance(args, dict):
                                item["location"] = {
                                    k: args[k]
                                    for k in ("block_id", "core_id", "core_type", "warp_id")
                                    if type(args.get(k)) is int
                                }
                            timeline.append(item)
                        if len(timeline) >= 1024:
                            truncated = True
                            break
            except (ValueError, TypeError, OSError):
                pass
        if path.suffix.lower() != ".csv" or size > 16 * 1024 * 1024 or len(tables) >= 32:
            continue
        rows = []
        with path.open(encoding="utf-8-sig", errors="replace", newline="") as stream:
            reader = csv.DictReader(stream)
            if not reader.fieldnames or len(reader.fieldnames) > 256:
                continue
            for index, row in enumerate(reader):
                if index >= 10000 or len(rows) >= 128:
                    truncated = True
                    break
                # Only rows bound to target names. Tables without a target name
                # stay in the raw inventory, never guessed into target metrics.
                matches = [
                    aliases[str(v).strip()]
                    for k, v in row.items()
                    if k and re.search(r"(op.?name|kernel.?name|name$)", k, re.I) and str(v).strip() in aliases
                ]
                has_name = any(k and re.search(r"(op.?name|kernel.?name|name$)", k, re.I) for k in row)
                if not matches and not (bound and not has_name):
                    continue
                metrics = {}
                for key, raw in row.items():
                    if (
                        not key
                        or len(key) > 180
                        or re.search(r"address|pointer|path|pid|task.?id|stream.?id", key, re.I)
                    ):
                        continue
                    try:
                        value = float(raw)
                    except (ValueError, TypeError):
                        continue
                    if math.isfinite(value):
                        metrics[key] = value
                if metrics:
                    item = dict(kernel=matches[0] if matches else bound, metrics=metrics)
                    label = row.get("sub_block_id")
                    if isinstance(label, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", label):
                        item["sub_block_id"] = label
                    rows.append(item)
        if rows:
            tables.append(dict(file=relative, rows=rows))
    if timeline:
        first = min(e["start_us"] for e in timeline)
        for event in timeline:
            event["start_us"] -= first
    return dict(
        tables=tables,
        kernel_timeline=timeline,
        raw_inventory=files,
        truncated=truncated,
        gaps=[
            "Only target-bound numeric CSV rows are projected; raw timeline/source artifacts remain archived.",
            "Native replay samples are not independent application repetitions.",
        ],
    )


def archive(root):
    root = Path(root)
    paths = [p for p in root.rglob("*") if p.is_file() and not p.is_symlink()]
    if len(paths) > 2048 or sum(p.stat().st_size for p in paths) > 64 * 1024 * 1024:
        raise ValueError("Native raw archive exceeds 64MiB; retain remote raw files")
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as bundle:
        for path in sorted(paths):
            bundle.add(path, arcname=path.relative_to(root).as_posix(), recursive=False)


if __name__ == "__main__":
    if sys.argv[2] == "--archive":
        archive(sys.argv[1])
    else:
        json.dump(project(sys.argv[1], json.loads(sys.argv[2])), sys.stdout)
