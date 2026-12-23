"""Bounded OOXML evidence; structural text/data, never a visual-quality verdict."""

import io
import math
import posixpath
import re
import zipfile
from xml.etree import ElementTree as E

from .office import NS, inventory

LIMIT = 20_000_000
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
C = "http://schemas.openxmlformats.org/drawingml/2006/chart"


class Package:
    def __init__(self, data):
        self.archive = zipfile.ZipFile(io.BytesIO(data))
        if sum(i.file_size for i in self.archive.infolist()) > LIMIT:
            raise ValueError("Expanded OOXML exceeds budget")
        names = self.archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError("Duplicate package part")

    def xml(self, path):
        raw = self.archive.read(path)
        if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
            raise ValueError("XML declarations unsupported")
        return E.fromstring(raw)

    def related(self, source, rid):
        directory, name = posixpath.split(source)
        rels = self.xml(posixpath.join(directory, "_rels", f"{name}.rels"))
        matches = [r for r in rels if r.get("Id") == rid]
        if len(matches) != 1 or matches[0].get("TargetMode") == "External":
            raise KeyError("Internal relationship unavailable")
        target = matches[0].get("Target", "")
        path = posixpath.normpath(target.lstrip("/") if target.startswith("/") else posixpath.join(directory, target))
        if path.startswith("../") or path.startswith("/") or "\\" in path:
            raise ValueError("Invalid package path")
        return path


def docx_text(data):
    doc = Package(data).xml("word/document.xml")
    body = doc.find("{" + W + "}body")
    if body is None:
        raise ValueError("Document body missing")
    if any(body.findall(f".//w:{tag}", {"w": W}) for tag in ("del", "ins", "altChunk")):
        raise KeyError("Tracked revisions or alternate content require explicit resolution")
    return "\n".join(
        "".join(t.text or "" for t in p.findall(".//w:t", {"w": W})) for p in body.findall(".//w:p", {"w": W})
    )


def number(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Nonfinite office number")
    return value


def xlsx_cell(data, sheet, cell):
    if not re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]{0,6}", cell):
        raise ValueError("Explicit A1 cell required")
    p = Package(data)
    book = p.xml("xl/workbook.xml")
    matches = [s for s in book.findall(".//s:sheet", {"s": S}) if s.get("name") == sheet]
    if len(matches) != 1:
        raise KeyError("Sheet absent or ambiguous")
    path = p.related("xl/workbook.xml", matches[0].get("{" + NS["r"] + "}id"))
    cells = [
        c for c in p.xml(path).findall(".//s:sheetData/s:row/s:c", {"s": S}) if c.get("r") == cell
    ]
    if len(cells) != 1:
        raise KeyError("Cell absent or ambiguous")
    c = cells[0]
    f = c.find("{" + S + "}f")
    v = c.find("{" + S + "}v")
    kind = c.get("t", "n")
    raw = None if v is None else v.text
    if kind == "inlineStr":
        value = "".join(t.text or "" for t in c.findall(".//s:t", {"s": S}))
    elif raw is None:
        value = None
    elif kind == "s":
        strings = p.xml("xl/sharedStrings.xml").findall("{" + S + "}si")
        value = "".join(t.text or "" for t in strings[int(raw)].findall(".//s:t", {"s": S}))
    elif kind == "b":
        if raw not in ("0", "1"):
            raise ValueError("Invalid boolean cell")
        value = raw == "1"
    elif kind == "n":
        value = number(raw)
    elif kind in ("str", "e"):
        value = raw
    else:
        raise KeyError("Cell type requires additional interpretation")
    return dict(
        sheet=sheet,
        cell=cell,
        value=value,
        formula=None if f is None else f.text,
        formula_present=f is not None,
        cell_type=kind,
        value_basis="unverified_formula_cache" if f is not None else "stored_cell",
    )


def pptx_data(data, slide, index, kind):
    pages = inventory(data)["pages"]
    if slide > len(pages):
        raise KeyError("Slide absent")
    p = Package(data)
    path = pages[slide - 1]["path"]
    root = p.xml(path)
    if kind == "table":
        tables = root.findall(".//a:tbl", {"a": NS["a"]})
        if index > len(tables):
            raise KeyError("Table absent")
        table = tables[index - 1]
        rows = []
        for row in table.findall("{" + NS["a"] + "}tr"):
            cells = []
            for cell in row.findall("{" + NS["a"] + "}tc"):
                if (
                    any(cell.get(k) not in (None, "0", "1") for k in ("gridSpan", "rowSpan"))
                    or cell.get("hMerge") in ("1", "true")
                    or cell.get("vMerge") in ("1", "true")
                ):
                    raise KeyError("Merged table cells need explicit handling")
                cells.append(
                    "\n".join(
                        "".join(t.text or "" for t in q.findall(".//a:t", {"a": NS["a"]}))
                        for q in cell.findall(".//a:p", {"a": NS["a"]})
                    )
                )
            rows.append(cells)
        return rows
    charts = root.findall(".//c:chart", {"c": C})
    if index > len(charts):
        raise KeyError("Chart absent")
    chart = p.xml(p.related(path, charts[index - 1].get("{" + NS["r"] + "}id")))

    def points(parent, path):
        node = parent.find(path)
        if node is None:
            raise KeyError("Unsupported chart data")
        count = node.find("{" + C + "}ptCount")
        pts = node.findall("{" + C + "}pt")
        if count is None or int(count.get("val")) != len(pts):
            raise ValueError("Incomplete chart cache")
        ordered = sorted(pts, key=lambda x: int(x.get("idx")))
        if [int(x.get("idx")) for x in ordered] != list(range(len(ordered))):
            raise ValueError("Sparse chart cache")
        return [x.findtext("{" + C + "}v") for x in ordered]

    result = []
    for ser in chart.findall(".//c:ser", {"c": C}):
        cat = ser.find("{" + C + "}cat")
        val = ser.find("{" + C + "}val")
        if cat is None or val is None:
            raise KeyError("Unsupported chart axes")
        basis = "literal" if val.find("{" + C + "}numLit") is not None else "cached_display"
        cats = points(
            cat,
            "{" + C + "}strLit"
            if cat.find("{" + C + "}strLit") is not None
            else "{" + C + "}strRef/{" + C + "}strCache",
        )
        vals = points(val, "{" + C + "}numLit" if basis == "literal" else "{" + C + "}numRef/{" + C + "}numCache")
        if len(cats) != len(vals):
            raise ValueError("Chart categories and values differ")
        result.append(dict(categories=cats, values=[number(x) for x in vals], value_basis=basis))
    if not result:
        raise KeyError("No supported chart series")
    return result
