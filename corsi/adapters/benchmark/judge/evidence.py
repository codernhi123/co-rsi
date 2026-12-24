# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded, deterministic extraction from digest-verified artifact bytes."""

import base64
import csv
import hashlib
import io
import json
import math
import posixpath
import re
import zipfile
from xml.etree import ElementTree

from .checks import Evidence, finite, strict_json
from .office import in_bounds, inventory
from .office_data import docx_text, pptx_data, xlsx_cell

MAX_BYTES = 20_000_000


def _is_strict_int(val):
    return isinstance(val, int) and not isinstance(val, bool)


def validate_source(spec):
    fields = {"id", "source", "name", "format", "selector", "public"}
    if not isinstance(spec, dict) or set(spec) != fields:
        raise ValueError("Evidence must declare id, source, name, format, selector and visibility")
    if any(not isinstance(spec[k], str) or not spec[k] for k in ("id", "source", "name", "format")):
        raise ValueError("Evidence identity and source must be nonempty strings")
    if spec.get("source") not in {"answer", "artifact", "reference"} or not isinstance(spec.get("public"), bool):
        raise ValueError("Invalid evidence source/visibility")
    selector = spec["selector"]
    if not isinstance(selector, dict):
        raise ValueError("Evidence selector must be an object")
    formats = {
        "raw_bytes": set(),
        "docx_pages": set(),
        "pdf_page_ocr": {"page", "language", "min_confidence"},
        "png_ocr": {"language", "min_confidence"},
        "file": {"formats"},
        "docx_index": set(),
        "xlsx_range": {"sheet", "start", "end"},
        "pdf_page_layout": {"page"},
        "text": set(),
        "json": {"path"},
        "csv_sum": {"column", "start", "stop", "scale"},
        "pptx_text": {"slide"},
        "pptx_number": {"slide", "prefix", "suffix", "scale"},
        "png": set(),
        "pptx_inventory": set(),
        "pptx_count": set(),
        "pptx_bounds": set(),
        "pptx_page": {"slide"},
        "pptx_table": {"slide", "index"},
        "pptx_chart": {"slide", "index"},
        "docx_text": set(),
        "xlsx_cell": {"sheet", "cell"},
        "xlsx_number": {"sheet", "cell"},
        "xlsx_recalculated_number": {"sheet", "cell"},
        "pdf_page_text": {"page"},
        "text_search": {"queries", "context_lines", "max_hits"},
        "text_lines": {"start", "end"},
    }
    if spec["format"] not in formats or set(selector) != formats[spec["format"]]:
        raise ValueError("Unsupported format or selector")
    if spec["format"] == "file":
        allowed = selector["formats"]
        if not isinstance(allowed, list) or not allowed or any(f not in formats or f == "file" for f in allowed):
            raise ValueError("Declare allowed extraction formats")
        if spec["source"] != "artifact":
            raise ValueError("On-demand file tools require an artifact")
    if spec["format"] == "xlsx_range" and any(not isinstance(selector[k], str) or not selector[k] for k in selector):
        raise ValueError("Explicit sheet/range required")
    if spec["source"] == "answer" and spec["format"] not in {"text", "text_search", "text_lines"}:
        raise ValueError("Answer evidence must be text")
    if spec["format"] == "text_search":
        from .retrieval import search

        search("", selector["queries"], context_lines=selector["context_lines"], max_hits=selector["max_hits"])
    if spec.get("format") == "text_lines" and (
        any(not _is_strict_int(selector.get(k)) for k in ("start", "end"))
        or not 1 <= selector.get("start", 0) <= selector.get("end", -1)
    ):
        raise ValueError("Explicit positive line interval required")
    if spec.get("format") == "json" and (
        not isinstance(selector.get("path"), list)
        or any(not (isinstance(k, str) or _is_strict_int(k)) for k in (selector.get("path") or ()))
    ):
        raise ValueError("JSON path requires string keys or integer indexes")
    if spec.get("format") == "csv_sum":
        if not isinstance(selector.get("column"), str) or not selector.get("column"):
            raise ValueError("CSV column is required")
        if any(not _is_strict_int(selector.get(k)) for k in ("start", "stop")) or not 1 <= selector.get(
            "start", 0
        ) <= selector.get("stop", -1):
            raise ValueError("CSV rows must declare a nonempty inclusive 1-based data range")
        scale = selector.get("scale")
        if not finite(scale) or scale <= 0:
            raise ValueError("CSV unit scale must be finite and positive")
    if spec.get("format") in {"pptx_text", "pptx_number", "pptx_page"} and (
        not _is_strict_int(selector.get("slide")) or selector.get("slide", 0) < 1
    ):
        raise ValueError("PPTX slide must be a positive integer")

    if spec.get("format") in {"pptx_table", "pptx_chart"} and any(
        not _is_strict_int(selector.get(k)) or selector.get(k, 0) < 1 for k in ("slide", "index")
    ):
        raise ValueError("Positive page and object index required")
    if spec.get("format") in {"xlsx_cell", "xlsx_number", "xlsx_recalculated_number"} and any(
        not isinstance(selector.get(k), str) or not selector.get(k) for k in ("sheet", "cell")
    ):
        raise ValueError("Explicit sheet and cell required")
    if spec.get("format") in {"pdf_page_text", "pdf_page_layout", "pdf_page_ocr"} and (
        not _is_strict_int(selector.get("page")) or selector.get("page", 0) < 1
    ):
        raise ValueError("Positive PDF page required")
    if spec["format"] in {"pdf_page_ocr", "png_ocr"}:
        if selector["language"] not in {"eng", "chi_sim", "eng+chi_sim"}:
            raise ValueError("Unsupported OCR language")
        if not finite(selector["min_confidence"]) or not 0 <= selector["min_confidence"] <= 100:
            raise ValueError("OCR confidence must be in [0,100]")
    if spec["format"] == "pptx_number":
        if not isinstance(selector["prefix"], str) or not selector["prefix"] or not isinstance(selector["suffix"], str):
            raise ValueError("PPTX numeric field needs explicit prefix and suffix")
        scale = selector["scale"]
        if not finite(scale) or scale <= 0:
            raise ValueError("PPTX unit scale must be finite and positive")


def _xml(archive, name):
    info = archive.getinfo(name)
    if info.file_size > MAX_BYTES:
        raise ValueError("XML exceeds extraction budget")
    raw = archive.read(info)
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ValueError("XML entity declarations are unsupported")
    return ElementTree.fromstring(raw)


def pptx_text(data, slide):
    """Read actual presentation order, rather than assuming slide filenames are order."""
    ns = {
        "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
        "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
        "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    }
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        presentation = _xml(archive, "ppt/presentation.xml")
        slides = presentation.findall("p:sldIdLst/p:sldId", ns)
        if slide > len(slides):
            raise KeyError("Requested slide is absent")
        rid = slides[slide - 1].get("{" + ns["r"] + "}id")
        rels = _xml(archive, "ppt/_rels/presentation.xml.rels")
        matches = [r for r in rels if r.get("Id") == rid and r.get("TargetMode") != "External"]
        if len(matches) != 1:
            raise ValueError("Invalid slide relationship")
        target = matches[0].get("Target", "")
        path = posixpath.normpath(target.lstrip("/") if target.startswith("/") else f"ppt/{target}")
        if not path.startswith("ppt/slides/"):
            raise ValueError("Invalid slide path")
        return "\n".join(t.text or "" for t in _xml(archive, path).findall(".//a:t", ns))


def extract(data, fmt, selector):
    if len(data) > MAX_BYTES:
        raise ValueError("Evidence exceeds extraction budget; no silent truncation")
    if fmt == "raw_bytes":
        return data, "bytes"
    if fmt == "docx_text":
        return docx_text(data), "text"
    if fmt in {"xlsx_cell", "xlsx_number"}:
        cell = xlsx_cell(data, selector["sheet"], selector["cell"])
        if fmt == "xlsx_cell":
            return cell, "structured"
        if cell["formula_present"]:
            raise KeyError("Formula needs independent recalculation; cached value is not proof")
        if not finite(cell["value"]):
            raise KeyError("No numeric stored cell value")
        return cell["value"], "number"
    if fmt in {"pptx_table", "pptx_chart"}:
        return pptx_data(data, selector["slide"], selector["index"], fmt.removeprefix("pptx_")), "structured"
    if fmt == "pptx_inventory":
        return inventory(data), "structured"
    if fmt == "pptx_count":
        return inventory(data)["page_count"], "number"
    if fmt == "pptx_bounds":
        return in_bounds(data), "structured"
    if fmt == "png":
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("Invalid PNG evidence")
        return "data:image/png;base64," + base64.b64encode(data).decode(), "image"
    if fmt in {"pptx_text", "pptx_number"}:
        text = pptx_text(data, selector["slide"])
        if fmt == "pptx_text":
            return text, "text"
        pattern = (
            re.escape(selector["prefix"]) + r"([+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+))" + re.escape(selector["suffix"])
        )
        matches = []
        for line in text.splitlines():
            matched = re.fullmatch(pattern, line)
            if matched is not None:
                matches.append(matched.group(1))
        if not matches:
            raise KeyError("Declared numeric field is absent")
        if len(matches) != 1:
            raise ValueError("Declared numeric field is ambiguous")
        value = float(matches[0]) * selector["scale"]
        if not math.isfinite(value):
            raise ValueError("Nonfinite PPTX value")
        return value, "number"
    text = data.decode("utf-8")
    if fmt == "text":
        return text, "text"
    if fmt == "json":
        value = strict_json(text)
        for key in selector["path"]:
            value = value[key]
        return value, "structured"
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError("Missing or ambiguous CSV headers")
    rows = list(reader)
    start, stop = selector["start"], selector["stop"]
    if stop > len(rows):
        raise KeyError("Declared CSV range is incomplete")
    start_idx = start - 1
    col_name = selector.get("column")
    if col_name not in (reader.fieldnames or ()):
        raise KeyError("Missing CSV column")
    values = [float(r.get(col_name)) for r in rows[start_idx:stop]]
    if not all(math.isfinite(v) for v in values):
        raise ValueError("Nonfinite CSV value")
    total = math.fsum(values) * selector["scale"]
    if not math.isfinite(total):
        raise ValueError("Nonfinite CSV total")
    return total, "number"


def collect(specs, read, *, render=None, convert=None):
    """read(spec) must only return authorized, verified bytes, or signal missing/error."""
    result = []
    for spec in specs:
        validate_source(spec)
        locator = f"{spec['source']}:{spec['name']}#{json.dumps(spec['selector'], sort_keys=True)}"
        sha = ""
        metadata = {}
        try:
            data = read(spec)
            if not isinstance(data, bytes):
                raise ValueError("Evidence reader must return bytes")
            sha = hashlib.sha256(data).hexdigest()
            metadata = dict(format=spec["format"], scope=dict(spec["selector"]))
            if len(data) > MAX_BYTES:
                raise ValueError("Evidence exceeds byte budget")
            if spec["format"] == "file":
                content = dict(byte_count=len(data), formats=spec["selector"]["formats"])
                kind = "file"
                metadata["coverage"] = dict(read_complete=False, scope="file_not_yet_inspected")
            elif spec["format"] == "docx_index":
                from .locations import docx_index

                content = docx_index(data)
                kind = "structured"
            elif spec["format"] == "xlsx_range":
                from .locations import xlsx_range

                content = xlsx_range(data, **spec["selector"])
                kind = "structured"
            elif spec["format"] in {"text_search", "text_lines"}:
                from .retrieval import lines, search

                if len(data) > MAX_BYTES:
                    raise ValueError("Text exceeds evidence budget")
                text = data.decode("utf-8")
                if spec["format"] == "text_search":
                    content = search(text, **spec["selector"])
                    kind = "structured"
                    metadata["coverage"] = {k: v for k, v in content.items() if k != "chunks"}
                else:
                    content, coverage = lines(text, **spec["selector"])
                    kind = "text"
                    metadata["coverage"] = coverage
            elif spec["format"] in {
                "pdf_page_text",
                "pdf_page_layout",
                "xlsx_recalculated_number",
                "docx_pages",
                "pdf_page_ocr",
                "png_ocr",
            }:
                if convert is None:
                    raise KeyError("Office converter not configured")
                converted = convert(data, spec["format"], spec["selector"])
                content, kind = converted["content"], converted["kind"]
                metadata.update(converted["metadata"])
                metadata["source_location"] = dict(
                    uri=locator, format=spec["format"], selector=spec["selector"], source_sha256=sha
                )
                if converted.get("status") == "missing":
                    result.append(
                        Evidence(
                            spec["id"],
                            content,
                            locator,
                            sha,
                            spec["public"],
                            status="missing",
                            kind=kind,
                            detail=converted.get("detail", "Insufficient extraction confidence"),
                            metadata=metadata,
                        )
                    )
                    continue
            elif spec["format"] == "pptx_page":
                if render is None:
                    raise KeyError("Renderer not configured")
                rendered = render(data)
                page = rendered["pages"][spec["selector"]["slide"]]
                content, kind = extract(page["data"], "png", {})
                metadata.update(
                    source_sha256=rendered["source_sha256"],
                    renderer_image=rendered["renderer_image"],
                    rendered_page_count=rendered["page_count"],
                    derived_sha256=page["sha256"],
                    artifact=page["artifact"],
                )
            else:
                content, kind = extract(data, spec["format"], spec["selector"])
            metadata["source_location"] = dict(
                uri=locator, format=spec["format"], selector=spec["selector"], source_sha256=sha
            )
            e = Evidence(spec["id"], content, locator, sha, spec["public"], kind=kind, metadata=metadata)
        except (KeyError, IndexError, FileNotFoundError):
            metadata["source_location"] = dict(
                uri=locator, format=spec["format"], selector=spec["selector"], source_sha256=sha
            )
            e = Evidence(
                spec["id"],
                None,
                locator,
                sha,
                spec["public"],
                status="missing",
                detail="Declared evidence or range is absent",
            )
        except (OSError, ValueError, TypeError, OverflowError, zipfile.BadZipFile, ElementTree.ParseError) as exc:
            metadata["source_location"] = dict(
                uri=locator, format=spec["format"], selector=spec["selector"], source_sha256=sha
            )
            e = Evidence(spec["id"], None, locator, sha, spec["public"], status="error", detail=type(exc).__name__)
        result.append(e)
    return result
