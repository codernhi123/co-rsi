# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pure cell comparator. The untrusted XLSX is only opened in the judge container."""

import datetime
import io
import json
import math
import re
from pathlib import Path


def normalize(value):
    # SkillOpt strips the last three characters of a serialized time, even without fractions.
    if isinstance(value, datetime.time):
        return str(value)[:-3]
    if isinstance(value, datetime.datetime):
        offset = value - datetime.datetime(1899, 12, 30)
        return round(offset.days + offset.seconds / 86400, 0)
    if isinstance(value, (int, float, str)):
        try:
            number = float(value)
            return round(number, 2) if math.isfinite(number) else value
        except (ValueError, OverflowError):
            return value or None
    return value


def regions(book, position):
    """Resolve explicit sheets, including quoted comma names and whole columns."""
    from openpyxl.utils.cell import range_boundaries

    # Some rows quote the sheet delimiter instead of the sheet name.
    position = re.sub(r"'([^',!]+)!([A-Za-z]+[0-9]+:[A-Za-z]+[0-9]+)'", r"'\1'!\2", position)
    position = re.sub(r"!'(?=[A-Za-z]+[0-9])", "'!", position).rstrip("'")
    for raw in re.split(r",(?=(?:[^']*'[^']*')*[^']*$)", position):
        sheet, bang, cells = raw.rpartition("!")
        name = sheet.strip().strip("' \"") if bang else book.sheetnames[0]
        cells = cells.strip().strip("' \"").replace("$", "")
        if name not in book.sheetnames or not cells:
            raise ValueError("Invalid reference region")
        # A source entry uses an abbreviated endpoint, e.g. B2:10.
        cells = re.sub(r"^([A-Za-z]+)([0-9]+):([0-9]+)$", r"\1\2:\1\3", cells)
        left, top, right, bottom = range_boundaries(cells)
        if not top and not bottom:
            top, bottom = 1, book[name].max_row
        if not all((left, top, right, bottom)) or left > right or top > bottom:
            raise ValueError("Invalid reference bounds")
        yield name, (left, top, right, bottom)


def compare(gold, output, position):
    from openpyxl import load_workbook

    source = load_workbook(io.BytesIO(gold), data_only=True)
    try:
        ranges = list(regions(source, position))
        if not ranges:
            raise ValueError("Empty reference region")
        try:
            result = load_workbook(io.BytesIO(output), data_only=True)
        except Exception:
            # Invalid candidate workbooks are failed submissions.
            return False
        try:
            for name, (left, top, right, bottom) in ranges:
                if name not in result.sheetnames:
                    return False
                a, b = source[name], result[name]
                for row in range(top, bottom + 1):
                    for col in range(left, right + 1):
                        x = normalize(a.cell(row, col).value)
                        y = normalize(b.cell(row, col).value)
                        if type(x) is not type(y) or x != y:
                            return False
            return True
        finally:
            result.close()
    finally:
        source.close()


def preview(workbook):
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(workbook), read_only=True)
    try:
        summary = []
        for sheet in book.worksheets[:8]:
            rows = sheet.iter_rows(max_row=6, max_col=10, values_only=True)
            sample = [[str(v)[:60] if v is not None else None for v in row] for row in rows]
            summary.append(dict(sheet=sheet.title, rows=sheet.max_row, columns=sheet.max_column, sample=sample))
        return json.dumps(summary, ensure_ascii=False)[:12000]
    finally:
        book.close()


if __name__ == "__main__":
    import sys

    root = Path("/job")
    sys.path.extend(str(p) for p in root.glob("*.whl"))
    ok = compare(
        (root / "expected.xlsx").read_bytes(),
        (root / "candidate.xlsx").read_bytes(),
        (root / "position.txt").read_text(encoding="utf-8"),
    )
    sys.stdout.buffer.write(b"PASS\n" if ok else b"FAIL\n")
