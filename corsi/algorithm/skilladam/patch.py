# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Apply a strictly bounded unified diff to one existing skill."""

import re

_HEADER = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@.*")


def apply(text, patch, path, limit):
    lines = patch.strip("\n").splitlines()
    if lines[:2] != [f"--- a/{path}", f"+++ b/{path}"]:
        raise ValueError("Expected one unified diff for the selected skill")
    source = text.splitlines()
    output, cursor, count, index = [], 0, 0, 2
    while index < len(lines):
        match = _HEADER.fullmatch(lines[index])
        if match is None or count >= limit:
            raise ValueError("Malformed or over-budget patch")
        old, old_count, new, new_count = match.groups()
        old_count, new_count = int(old_count or 1), int(new_count or 1)
        start = int(old) - bool(old_count)
        if not cursor <= start <= len(source):
            raise ValueError("Invalid or overlapping hunk positions")
        output.extend(source[cursor:start])
        if int(new) - bool(new_count) != len(output):
            raise ValueError("Invalid new hunk position")
        cursor, index, count = start, index + 1, count + 1
        removed, added = 0, 0
        while index < len(lines) and not lines[index].startswith("@@"):
            line = lines[index]
            if not line or line[0] not in " +-":
                raise ValueError("Unsupported unified diff line")
            marker, body = line[0], line[1:]
            if marker != "+":
                if cursor >= len(source) or source[cursor] != body:
                    raise ValueError("Hunk does not match its source")
                cursor += 1
                removed += 1
            if marker != "-":
                output.append(body)
                added += 1
            index += 1
        if (removed, added) != (old_count, new_count):
            raise ValueError("Hunk length differs from its header")
    if not count:
        raise ValueError("No patch hunks")
    output.extend(source[cursor:])
    return "\n".join(output) + ("\n" if text.endswith("\n") else "")
