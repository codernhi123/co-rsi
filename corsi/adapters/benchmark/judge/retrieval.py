"""Literal navigation with complete search scope and exact line evidence."""


def search(text, queries, *, context_lines, max_hits):
    if not isinstance(text, str) or not isinstance(queries, list):
        raise ValueError("Nonempty literal single-line queries required")
    if not queries or any(not isinstance(q, str) or not q or "\n" in q for q in queries):
        raise ValueError("Nonempty literal single-line queries required")
    if not (isinstance(context_lines, int) and (not isinstance(context_lines, bool))) or not 0 <= context_lines <= 20:
        raise ValueError("Invalid search bounds")
    if not (isinstance(max_hits, int) and (not isinstance(max_hits, bool))) or not 1 <= max_hits <= 100:
        raise ValueError("Invalid search bounds")
    source_lines = text.splitlines()
    hits = []
    for number, line in enumerate(source_lines, 1):
        matched = [q for q in queries if q.casefold() in line.casefold()]
        if matched:
            hits.append(dict(line=number, queries=matched))
    windows = []
    for hit in hits[:max_hits]:
        start = max(1, hit["line"] - context_lines)
        end = min(len(source_lines), hit["line"] + context_lines)
        if windows and start <= windows[-1][1] + 1:
            windows[-1][1] = max(end, windows[-1][1])
        else:
            windows.append([start, end])
    selected = set(n for start, end in windows for n in range(start, end + 1))
    gaps = []
    begin = None
    for n in range(1, len(source_lines) + 2):
        absent = n <= len(source_lines) and n not in selected
        if absent and begin is None:
            begin = n
        elif not absent and begin is not None:
            gaps.append([begin, n - 1])
            begin = None
    return dict(
        queries=queries,
        match_mode="casefold_literal_per_line",
        total_lines=len(source_lines),
        searched_range=[1, len(source_lines)],
        search_complete=True,
        matched_lines=len(hits),
        returned_hits=min(len(hits), max_hits),
        hits_truncated=len(hits) > max_hits,
        chunks=[dict(start_line=a, end_line=b, text="\n".join(source_lines[slice(a - 1, b)])) for a, b in windows],
        selected_ranges=windows,
        unread_ranges=gaps,
        read_complete=not gaps,
        interpretation=(
            "No literal match does not establish semantic absence. Search scope and reading coverage are different."
        ),
    )


def lines(text, start, end):
    values = text.splitlines()
    if (
        not (isinstance(start, int) and not isinstance(start, bool))
        or not (isinstance(end, int) and not isinstance(end, bool))
        or not 1 <= start <= end <= len(values)
    ):
        raise KeyError("Declared line range unavailable")
    return "\n".join(values[slice(start - 1, end)]), dict(
        total_lines=len(values),
        selected_ranges=[[start, end]],
        unread_ranges=([[1, start - 1]] if start > 1 else []) + ([[end + 1, len(values)]] if end < len(values) else []),
        read_complete=start == 1 and end == len(values),
    )
