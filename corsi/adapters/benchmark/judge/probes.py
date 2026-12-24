# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Zero-dependency stdlib verification primitives for self-supervised and hybrid grading.

Word/PPT structural extraction and fixed-cell Office inspection live in
`corsi.adapters.benchmark.judge` (`office.py` / `office_data.py`); this module provides
in-memory (`bytes` / `Mapping`, or `Path` for offline use) self-supervised invariants:
  - Whole-sheet `.xlsx` dynamic formula provenance vs error scan (`inspect_xlsx_ooxml`)
  - Tolerant numeric/string cell comparison (`compare_cells_tolerant`)
  - Column-order-independent CSV schema, grounding & sum conservation (`verify_csv_schema_and_conservation`)
  - In-memory SQLite state diff + zero-collateral check (`sqlite_state_diff`)
  - Workspace digest-manifest / directory zero-collateral guard (`workspace_collateral_guard`)
  - Multi-turn JSON DB record-level diff & per-turn user confirmation guard (`json_state_diff_and_confirmation_guard`)
  - Prerequisite DAG check lock (`apply_prerequisite_dag`, re-exported from `corsi.kernel.evaluation.coplay`)
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import sqlite3
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any
from xml.etree import ElementTree as ET

from corsi.kernel.evaluation.coplay import apply_prerequisite_dag

from .evidence import MAX_BYTES
from .office_data import NS, Package, S

MAX_PROBE_BYTES = MAX_BYTES
EXCEL_ERROR_TOKENS = frozenset({"#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!", "#NULL!"})
_CSV_BAD_TOKENS = frozenset({"nan", "null", "none", "???", "todo", "tbd", "#ref!", "#value!", "#n/a"})
_FK_EXACT_NAMES = frozenset({"phone_number", "email", "tool_name", "discoverable_tool_name", "agent_tool_name", "id"})

_EN_AFFIRM_RE = re.compile(
    r"\b(?:yes|yep|yeah|confirm|confirmed|go\s+ahead|go\s+for\s+it|proceed|sure|okay|ok"
    r"|approve|approved|agreed|sounds\s+good|looks\s+good|that\s+works|works\s+for\s+me"
    r"|please\s+do(?:\s+(?:it|that|so))?)\b",
    re.IGNORECASE,
)
_ZH_AFFIRM_RE = re.compile(r"(?:确认|同意|可以|好的|好吧|没问题|办吧|继续|请帮我办理|准许)")
_EN_ABORT_RE = re.compile(
    r"(?:\b(?:wait|hold\s+on|never\s+mind|cancel\s+that)\b"
    r"|\b(?:don't|do\s+not|cannot|can't|won't)\s+"
    r"(?:confirm|proceed|approve|cancel|rebook|refund|modify|change|charge|book|delete|update|do)\b)",
    re.IGNORECASE,
)
_EN_CLAUSE_NEGATION_RE = re.compile(
    r"(?:^\s*(?:no|nope|nah|stop)\b"
    r"|\bnot\s+(?:sure|certain|ready|ok|okay|yet|confirm|confirmed|approved)\b"
    r"|\bunsure\b)",
    re.IGNORECASE,
)
_ZH_ABORT_RE = re.compile(
    r"(?:不确认|不太确认|不确定|还没确认|无法确认|不同意|不可以|先不要|不要办|先别|别办|别改|别退|等等|算了|暂不)"
)
_ZH_CLAUSE_QUESTION_RE = re.compile(r"(?:可以帮我.{0,30}[吗？?]|请问可以.{0,30}[吗？?])")
_EN_REQUEST_QUESTION_RE = re.compile(r"^\s*(?:can|could|would|will)\s+you\b.*\?\s*$", re.IGNORECASE)
_ID_TOKEN_RE = re.compile(r"[A-Za-z0-9_#@.-]{2,64}")


def _norm_key(name: str) -> str:
    return " ".join(name.strip().lower().split())


def _normalize_rel_manifest_path(raw_path: str | Path) -> str:
    """Normalize relative workspace manifest paths without stripping leading dots from dotfiles."""
    posix = PurePosixPath(str(raw_path).replace("\\", "/").strip())
    parts = [part for part in posix.parts if part not in ("", "/", ".")]
    return "/".join(parts)


def _read_bounded_bytes(source: bytes | bytearray | Path, *, max_bytes: int = MAX_PROBE_BYTES) -> bytes:
    if isinstance(source, (bytes, bytearray)):
        raw = bytes(source)
        if len(raw) > max_bytes:
            raise ValueError(f"Input bytes ({len(raw)}) exceed budget ({max_bytes})")
        return raw
    file_path = Path(source)
    if not file_path.is_file() or file_path.is_symlink():
        raise FileNotFoundError(f"Regular file required: {file_path}")
    size = file_path.stat().st_size
    if size > max_bytes:
        raise ValueError(f"File size ({size}) exceeds budget ({max_bytes})")
    return file_path.read_bytes()


def _decode_xlsx_cell_value(c_el: ET.Element, kind: str, raw_v: str | None, shared_strings: Sequence[str]) -> Any:
    if kind == "inlineStr":
        return "".join(t_el.text or "" for t_el in c_el.findall(f".//{{{S}}}t"))
    if raw_v is None:
        return None
    if kind == "s":
        idx = int(raw_v)
        return shared_strings[idx] if 0 <= idx < len(shared_strings) else raw_v
    if kind == "b":
        return raw_v == "1"
    if kind in ("str", "e"):
        return raw_v
    try:
        f_num = float(raw_v)
        return int(f_num) if f_num.is_integer() and "." not in raw_v else f_num
    except ValueError:
        return raw_v


def inspect_xlsx_ooxml(source: bytes | bytearray | Path) -> dict[str, Any]:
    """In-memory `.xlsx` whole-workbook inspector reusing `common.judge.office_data.Package`."""
    pkg = Package(_read_bounded_bytes(source))
    try:
        ss_els = (
            pkg.xml("xl/sharedStrings.xml").findall(f"{{{S}}}si")
            if "xl/sharedStrings.xml" in pkg.archive.namelist()
            else ()
        )
        shared_strings = ["".join(t_el.text or "" for t_el in si.findall(f".//{{{S}}}t")) for si in ss_els]
        wb_root = pkg.xml("xl/workbook.xml")
        sheets: dict[str, dict[str, Any]] = {}
        norm_lookup: dict[str, str] = {}
        cell_xpath = f".//{{{S}}}sheetData/{{{S}}}row/{{{S}}}c"
        rel_attr = "{" + NS.get("r", "") + "}id"

        for sh in wb_root.findall(f".//{{{S}}}sheet"):
            title = sh.get("name", "")
            sh_root = pkg.xml(pkg.related("xl/workbook.xml", sh.get(rel_attr, "")))
            cells: dict[str, dict[str, Any]] = {}
            formula_cells: list[str] = []
            uncached_formula_cells: list[str] = []
            error_cells: list[tuple[str, str]] = []

            for c_el in sh_root.findall(cell_xpath):
                coord = c_el.get("r", "")
                if not coord:
                    continue
                kind = c_el.get("t", "n")
                f_el, v_el = c_el.find(f"{{{S}}}f"), c_el.find(f"{{{S}}}v")
                has_formula = f_el is not None
                val = _decode_xlsx_cell_value(c_el, kind, v_el.text if v_el is not None else None, shared_strings)
                if has_formula:
                    formula_cells.append(coord)
                    if val in (None, ""):
                        uncached_formula_cells.append(coord)
                if kind == "e" or (isinstance(val, str) and val.strip().upper() in EXCEL_ERROR_TOKENS):
                    error_cells.append((coord, str(val)))
                cells[coord] = {
                    "value": val,
                    "formula": (f_el.text or "") if has_formula else None,
                    "formula_present": has_formula,
                    "cell_type": kind,
                    "value_basis": "unverified_formula_cache" if has_formula else "stored_literal",
                }

            sheets[title] = {
                "title": title,
                "cells": cells,
                "non_empty_count": sum(
                    1 for info in cells.values() if info.get("value") not in (None, "") or info.get("formula_present")
                ),
                "formula_cells": formula_cells,
                "uncached_formula_cells": uncached_formula_cells,
                "error_cells": error_cells,
            }
            norm_lookup[_norm_key(title)] = title
    finally:
        pkg.archive.close()

    def _resolve_sheet(query: str) -> dict[str, Any] | None:
        return sheets.get(query) or sheets.get(norm_lookup.get(_norm_key(query), ""))

    return {"sheet_names": list(sheets), "sheets": sheets, "resolve_sheet": _resolve_sheet}


def _coerce_numeric(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(val) else None
    if not isinstance(val, str):
        return None
    cleaned = val.strip().replace(",", "")
    if cleaned.startswith("$"):
        cleaned = cleaned[1:].strip()
    scale = 0.01 if cleaned.endswith("%") else 1.0
    if scale != 1.0:
        cleaned = cleaned[:-1].strip()
    if not cleaned:
        return None
    try:
        num = float(cleaned) * scale
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def compare_cells_tolerant(
    v1: Any,
    v2: Any,
    *,
    abs_tol: float = 1e-2,
    rel_tol: float = 1e-4,
    case_insensitive_str: bool = True,
) -> bool:
    """SpreadsheetBench-inspired tolerant cell comparator preventing common false kills."""
    e1 = v1 is None or (isinstance(v1, str) and not v1.strip())
    e2 = v2 is None or (isinstance(v2, str) and not v2.strip())
    if e1 or e2:
        return e1 and e2
    if isinstance(v1, bool) or isinstance(v2, bool):
        return isinstance(v1, bool) and isinstance(v2, bool) and v1 == v2
    n1, n2 = _coerce_numeric(v1), _coerce_numeric(v2)
    if n1 is not None and n2 is not None:
        return math.isclose(n1, n2, abs_tol=abs_tol, rel_tol=rel_tol)
    s1, s2 = " ".join(str(v1).split()), " ".join(str(v2).split())
    return s1.lower() == s2.lower() if case_insensitive_str else s1 == s2


def verify_csv_schema_and_conservation(
    csv_source: bytes | bytearray | Path,
    *,
    required_columns: Sequence[str],
    min_rows: int = 1,
    unique_key_columns: Sequence[str] = (),
    allowed_source_ids: Mapping[str, set[str]] | None = None,
    expected_column_sums: Mapping[str, tuple[float, float]] | None = None,
) -> tuple[bool, str]:
    """Column-order-independent CSV contract & conservation checker (`DA-Code` + `TravelPlanner`)."""
    try:
        raw_bytes = _read_bounded_bytes(csv_source)
    except (OSError, ValueError) as exc:
        return False, f"Invalid or unreadable CSV source: {exc}"
    if not raw_bytes:
        return False, "Missing or empty CSV content"
    try:
        text_content = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        return False, f"CSV is not valid UTF-8: {exc}"

    try:
        stream = io.StringIO(text_content, newline="")
        header_row = next(csv.reader(stream), None)
        if not header_row:
            return False, "CSV has no header row"
        if any(not str(h_val).strip() for h_val in header_row):
            return False, f"CSV contains empty column header in {header_row!r}"
        seen_norm: dict[str, str] = {}
        dup_headers: list[str] = []
        for raw_h in header_row:
            nk = _norm_key(raw_h)
            if nk in seen_norm:
                dup_headers.append(raw_h)
            else:
                seen_norm[nk] = raw_h
        if dup_headers:
            return False, f"Duplicate CSV column headers {dup_headers}; actual headers={header_row}"
        raw_headers = list(header_row)
        norm_to_actual = dict(seen_norm)
        missing = [col for col in required_columns if _norm_key(col) not in norm_to_actual]
        if missing:
            return False, f"Missing required columns {missing}; actual headers={raw_headers}"
        reader = csv.DictReader(io.StringIO(text_content, newline=""))
        rows = list(reader)
    except csv.Error as exc:
        return False, f"Malformed CSV content: {exc}"
    for r_idx, row in enumerate(rows, start=1):
        if None in row:
            return False, f"Row {r_idx} has extra unheaded fields: {row.get(None)!r}"
    if len(rows) < min_rows:
        return False, f"Expected >= {min_rows} data rows, got {len(rows)}"

    for r_idx, row in enumerate(rows, start=1):
        for col in required_columns:
            act_col = norm_to_actual.get(_norm_key(col), col)
            cell_txt = (row.get(act_col) or "").strip()
            if not cell_txt or cell_txt.lower() in _CSV_BAD_TOKENS:
                return False, f"Row {r_idx} column {act_col!r} has empty/placeholder value {cell_txt!r}"

    if unique_key_columns:
        missing_keys = [col for col in unique_key_columns if _norm_key(col) not in norm_to_actual]
        if missing_keys:
            return False, f"Missing unique key columns {missing_keys}"
        key_cols = [norm_to_actual.get(_norm_key(col), col) for col in unique_key_columns]
        seen_keys: set[tuple[str, ...]] = set()
        for r_idx, row in enumerate(rows, start=1):
            key_tuple = tuple((row.get(col) or "").strip() for col in key_cols)
            if key_tuple in seen_keys:
                return False, f"Duplicate primary key {key_tuple} at row {r_idx}"
            seen_keys.add(key_tuple)

    for col, allowed_set in (allowed_source_ids or {}).items():
        act_col = norm_to_actual.get(_norm_key(col))
        if not act_col:
            return False, f"Grounding column {col!r} missing"
        for r_idx, row in enumerate(rows, start=1):
            val = (row.get(act_col) or "").strip()
            if val not in allowed_set:
                return False, f"Row {r_idx} {act_col}={val!r} is ungrounded in source dataset"

    for col, (exp_sum, tol) in (expected_column_sums or {}).items():
        act_col = norm_to_actual.get(_norm_key(col))
        if not act_col:
            return False, f"Sum column {col!r} missing"
        total = 0.0
        for r_idx, row in enumerate(rows, start=1):
            num = _coerce_numeric(row.get(act_col))
            if num is None:
                return False, f"Row {r_idx} {act_col}={row.get(act_col)!r} is non-numeric"
            total += num
        if not math.isfinite(total):
            return False, f"Numeric overflow while summing {act_col}"
        if abs(total - exp_sum) > tol:
            return False, f"Conservation sum mismatch on {act_col}: got {total:.4f}, expected {exp_sum:.4f} ± {tol}"

    return True, f"CSV valid ({len(rows)} rows, {len(raw_headers)} cols)"


def _fuzzy_text_contains_all_keywords(actual: Any, expected: Any) -> bool:
    act_str = " ".join(re.findall(r"[a-z0-9\u4e00-\u9fff]+", str(actual).lower()))
    tokens = (
        [str(x).lower().strip() for x in expected if str(x).strip()]
        if isinstance(expected, (list, tuple, set))
        else re.findall(r"[a-z0-9\u4e00-\u9fff]+", str(expected).lower())
    )
    return all(tok in act_str for tok in tokens)


def _load_sqlite_bytes_into_memory(
    conn: sqlite3.Connection, raw_bytes: bytes, *, force_temp_fallback: bool = False
) -> None:
    deserialize_fn = getattr(conn, "deserialize", None)
    if callable(deserialize_fn) and not force_temp_fallback:
        deserialize_fn(raw_bytes)
        return
    with tempfile.TemporaryDirectory(prefix="corsi_sqlite_probe_") as tmp_dir:
        tmp_db = Path(tmp_dir) / "snapshot.sqlite"
        tmp_db.write_bytes(raw_bytes)
        src_conn = sqlite3.connect(f"file:{tmp_db.as_posix()}?mode=ro", uri=True)
        try:
            src_conn.backup(conn)
        finally:
            src_conn.close()


def _dump_sqlite_source(
    db_source: bytes | bytearray | Path, *, force_temp_fallback: bool = False
) -> dict[str, list[dict[str, Any]]]:
    raw_bytes = _read_bounded_bytes(db_source)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        _load_sqlite_bytes_into_memory(conn, raw_bytes, force_temp_fallback=force_temp_fallback)
        query = "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        tables = [str(rec[0]) for rec in conn.execute(query).fetchall()]
        return {
            tbl: [dict(rec) for rec in conn.execute(f'SELECT * FROM "{tbl.replace(chr(34), chr(34) * 2)}"')]
            for tbl in tables
        }
    finally:
        conn.close()


def sqlite_state_diff(
    before_db: bytes | bytearray | Path,
    after_db: bytes | bytearray | Path,
    *,
    target_table: str,
    expected_added_rows: Sequence[Mapping[str, Any]] = (),
    expected_removed_pks: Sequence[Any] = (),
    pk_column: str = "id",
    free_form_fields: Sequence[str] = (),
    ignore_columns: Sequence[str] = (),
) -> dict[str, Any]:
    """In-memory SQLite differential verifier (`no_op_fail` + `no_op_pass`)."""
    free_set, ignore_set, removed_set = set(free_form_fields), set(ignore_columns), set(expected_removed_pks)
    before_all, after_all = _dump_sqlite_source(before_db), _dump_sqlite_source(after_db)
    collateral_errors = [
        f"Untouched table {tbl!r} was modified"
        for tbl in sorted(set(before_all) | set(after_all))
        if tbl != target_table and before_all.get(tbl) != after_all.get(tbl)
    ]
    after_rows = after_all.get(target_table)
    if after_rows is None:
        return {
            "passed": False,
            "positive_goal_passed": False,
            "zero_collateral_passed": False,
            "receipt": f"Target table {target_table!r} missing in after_db",
        }

    def _strip(row: Mapping[str, Any]) -> dict[str, Any]:
        return {key: val for key, val in row.items() if key not in ignore_set and not key.startswith("_")}

    before_by_pk = {row.get(pk_column): _strip(row) for row in before_all.get(target_table, []) if pk_column in row}
    after_by_pk = {row.get(pk_column): _strip(row) for row in after_rows if pk_column in row}
    goal_errors = [f"Expected removed {pk_column}={pk!r} still present" for pk in removed_set if pk in after_by_pk]

    for b_pk, b_row in before_by_pk.items():
        if b_pk in removed_set:
            continue
        after_match = after_by_pk.get(b_pk)
        if after_match is None:
            collateral_errors.append(f"Pre-existing row {pk_column}={b_pk!r} was unexpectedly deleted")
        elif after_match != b_row:
            collateral_errors.append(f"Pre-existing row {pk_column}={b_pk!r} was unexpectedly altered")

    new_rows = [_strip(row) for row in after_rows if pk_column not in row or row.get(pk_column) not in before_by_pk]

    def _matches(cand: Mapping[str, Any], spec: Mapping[str, Any]) -> bool:
        return all(
            key in cand
            and (
                _fuzzy_text_contains_all_keywords(cand.get(key), val)
                if key in free_set
                else compare_cells_tolerant(cand.get(key), val, case_insensitive_str=False)
            )
            for key, val in spec.items()
        )

    used: set[int] = set()
    for idx_e, exp_row in enumerate(expected_added_rows):
        hit = next((idx for idx, nr in enumerate(new_rows) if idx not in used and _matches(nr, exp_row)), None)
        if hit is None:
            goal_errors.append(f"Expected added row #{idx_e + 1} {dict(exp_row)} not found in new rows")
        else:
            used.add(hit)

    extra = len(new_rows) - len(used)
    if extra > 0:
        collateral_errors.append(f"{extra} unexpected extra row(s) inserted into {target_table!r}")

    pos_ok, col_ok = not goal_errors, not collateral_errors
    return {
        "passed": pos_ok and col_ok,
        "positive_goal_passed": pos_ok,
        "zero_collateral_passed": col_ok,
        "receipt": "SQLite diff & zero-collateral verified"
        if (pos_ok and col_ok)
        else "; ".join(goal_errors + collateral_errors),
    }


def _to_digest_manifest(source: Mapping[str, str] | Path, *, ignore_dir_names: set[str]) -> dict[str, str]:
    if isinstance(source, Mapping):
        return {_normalize_rel_manifest_path(key): str(val) for key, val in source.items()}
    root = Path(source)
    manifest: dict[str, str] = {}
    for entry in sorted(root.rglob("*")):
        rel_path = entry.relative_to(root)
        ignored = any(part in ignore_dir_names for part in rel_path.parts)
        if not ignored and entry.is_file() and not entry.is_symlink():
            with entry.open("rb") as fh:
                manifest[rel_path.as_posix()] = hashlib.file_digest(fh, "sha256").hexdigest()
    return manifest


def workspace_collateral_guard(
    before_source: Mapping[str, str] | Path,
    after_source: Mapping[str, str] | Path,
    *,
    allowed_modified_rel_paths: Sequence[str] = (),
    ignore_dir_names: Sequence[str] = (".git", "__pycache__", ".pytest_cache", ".cache", ".config", ".opencode"),
) -> tuple[bool, str]:
    """Verify pre-existing files outside `allowed_modified_rel_paths` were NOT deleted or altered."""
    allowed = {_normalize_rel_manifest_path(rel) for rel in allowed_modified_rel_paths}
    skip = set(ignore_dir_names)
    before_map = _to_digest_manifest(before_source, ignore_dir_names=skip)
    after_map = _to_digest_manifest(after_source, ignore_dir_names=skip)
    violations: list[str] = []
    for rel, before_sha in sorted(before_map.items()):
        if rel in allowed:
            continue
        after_sha = after_map.get(rel)
        if after_sha is None:
            violations.append(f"protected input deleted: {rel}")
        elif after_sha != before_sha:
            violations.append(f"protected input modified: {rel}")
    if violations:
        return False, "Collateral damage detected: " + "; ".join(violations[:5])
    return True, "Zero collateral damage on protected workspace files"


def _is_explicit_user_confirmation(text: str) -> bool:
    cleaned = text.strip()
    if not cleaned or _EN_ABORT_RE.search(cleaned) or _ZH_ABORT_RE.search(cleaned):
        return False
    for raw_clause in re.findall(r"[^.!?\n。！？]+[.!?\n。！？]*", cleaned):
        clause = raw_clause.strip()
        if not clause or "?" in clause or "？" in clause:
            continue
        if _EN_CLAUSE_NEGATION_RE.search(clause) or _ZH_CLAUSE_QUESTION_RE.search(clause):
            continue
        if not _EN_REQUEST_QUESTION_RE.search(clause) and (
            _EN_AFFIRM_RE.search(clause) or _ZH_AFFIRM_RE.search(clause)
        ):
            return True
    return False


def _collect_string_tokens(obj: Any, out: set[str]) -> None:
    if isinstance(obj, str):
        out.add(obj.strip())
        for tok in _ID_TOKEN_RE.findall(obj):
            out.add(tok)
            stripped = tok.rstrip(".,;:!?)]}\"'")
            if stripped:
                out.add(stripped)
    elif isinstance(obj, Mapping):
        for key, val in obj.items():
            if isinstance(key, str):
                out.add(key)
            _collect_string_tokens(val, out)
    elif isinstance(obj, (list, tuple, set)):
        for item in obj:
            _collect_string_tokens(item, out)


def _as_record_mapping(col_val: Any) -> Mapping[str, Any] | None:
    if isinstance(col_val, Mapping):
        if "data" in col_val and set(col_val) <= {"data", "notes"} and isinstance(col_val.get("data"), (Mapping, list)):
            return _as_record_mapping(col_val.get("data"))
        return col_val
    if not isinstance(col_val, list):
        return None
    if not col_val:
        return {}
    if not all(isinstance(x, Mapping) for x in col_val):
        return None
    for pk in (key for key in col_val[0] if isinstance(key, str) and (key == "id" or key.endswith("_id"))):
        keys = [str(item.get(pk) or "").strip() for item in col_val]
        if all(keys) and len(set(keys)) == len(keys):
            return dict(zip(keys, col_val, strict=True))
    return None


def _extract_record_fk_tokens(rec_body: Any) -> set[str]:
    if not isinstance(rec_body, Mapping):
        return set()
    out: set[str] = set()
    for key, val in rec_body.items():
        if not isinstance(key, str) or not isinstance(val, str):
            continue
        cleaned = val.strip()
        if cleaned and (key in _FK_EXACT_NAMES or key.endswith("_id")):
            out.add(cleaned)
    return out


def _expand_referenced_ids(events: Sequence[Mapping[str, Any]], before_state: Mapping[str, Any]) -> set[str]:
    cur: set[str] = set()
    trusted_user_events = [ev for ev in events if str(ev.get("role") or "").lower().strip() == "user"]
    _collect_string_tokens(trusted_user_events, cur)
    if not cur:
        return cur
    for _ in range(2):
        added: set[str] = set()
        for col_val in before_state.values():
            rec_map = _as_record_mapping(col_val)
            if rec_map is None:
                continue
            for rec_id, rec_body in rec_map.items():
                if ({str(rec_id)} | _extract_record_fk_tokens(rec_body)) & cur:
                    added.add(str(rec_id))
                    _collect_string_tokens(rec_body, added)
        if not (added - cur):
            break
        cur |= added
    return cur


def _audit_target_collection_records(
    col_name: str,
    before_col: Any,
    after_col: Any,
    *,
    allowed_ids: set[str] | None,
    referenced_ids: set[str],
    has_events: bool,
) -> list[str]:
    before_map, after_map = _as_record_mapping(before_col), _as_record_mapping(after_col)
    if before_map is None or after_map is None:
        return []
    all_keys = sorted(set(before_map) | set(after_map), key=str)
    if allowed_ids is not None:
        return [
            f"Unrelated record {col_name}[{str(rk)!r}] was modified or deleted"
            for rk in all_keys
            if str(rk) not in allowed_ids and before_map.get(rk) != after_map.get(rk)
        ]
    if has_events:
        if all_keys == ["active_user"] and set(before_map) == set(after_map):
            return []
        errors: list[str] = []
        for rk in all_keys:
            rk_str = str(rk)
            if before_map.get(rk) == after_map.get(rk) or rk_str in referenced_ids:
                continue
            if rk not in before_map and rk in after_map:
                after_fks = _extract_record_fk_tokens(after_map.get(rk))
                if not after_fks or (after_fks & referenced_ids):
                    continue
            errors.append(f"Unreferenced record {col_name}[{rk_str!r}] was modified, added, or deleted")
        return errors
    if len(before_map) >= 2 and not after_map:
        return [f"Target collection {col_name!r} had all {len(before_map)} records wiped"]
    return []


_ACTION_SYNONYMS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (
        ("cancel", "void", "abort", "revoke"),
        ("cancel", "cancelling", "canceled", "cancellation", "void", "abort", "revoke", "取消", "退订", "作废", "撤销"),
    ),
    (
        ("delete", "remove", "drop", "erase"),
        ("delete", "deleting", "deleted", "remove", "removing", "drop", "erase", "删除", "移除", "清除"),
    ),
    (
        ("update", "modify", "edit", "change", "patch", "set", "rename"),
        (
            "update",
            "updating",
            "updated",
            "modify",
            "modifying",
            "edit",
            "change",
            "changing",
            "set",
            "patch",
            "rename",
            "修改",
            "更新",
            "变更",
            "更改",
            "调整",
        ),
    ),
    (("refund", "reimburse"), ("refund", "refunding", "reimburse", "退款", "退费", "返还")),
    (("rebook", "reschedule"), ("rebook", "rebooking", "reschedule", "rescheduling", "改签", "改期", "重订")),
    (
        ("book", "reserve", "create", "add", "insert"),
        ("book", "booking", "reserve", "create", "creating", "add", "adding", "insert", "预订", "预定", "创建", "新增"),
    ),
    (
        ("transfer", "send", "pay", "charge"),
        ("transfer", "transferring", "send", "sending", "pay", "paying", "charge", "charging", "转账", "支付", "扣款"),
    ),
)
_FREE_TEXT_ARG_KEYS = frozenset({"reason", "note", "notes", "comment", "message", "description", "summary"})
_GENERIC_ENUM_ARG_KEYS = frozenset({"status", "state", "action", "mode", "type", "currency"})
_ID_ARG_PREFIXES = (
    "order",
    "reservation",
    "booking",
    "account",
    "user",
    "item",
    "flight",
    "ticket",
    "record",
    "target",
)
_NUMBER_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])[-+]?\d+(?:,\d{3})*(?:\.\d+)?")


def _parse_tool_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    return {}


def _extract_event_tool_calls(ev: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    flat = str(ev.get("tool") or ev.get("tool_name") or "").strip()
    if flat:
        raw_flat = ev.get("args") if ev.get("args") is not None else ev.get("arguments")
        calls.append((flat, _parse_tool_args(raw_flat)))
    raw_calls = ev.get("tool_calls")
    if isinstance(raw_calls, Sequence) and not isinstance(raw_calls, (str, bytes)):
        for call in raw_calls:
            if not isinstance(call, Mapping):
                continue
            fn_obj = call.get("function")
            fn_map = fn_obj if isinstance(fn_obj, Mapping) else {}
            cand = str(call.get("name") or fn_map.get("name") or "").strip()
            if not cand:
                continue
            raw_arg = call.get("arguments")
            if raw_arg is None:
                raw_arg = call.get("args") if call.get("args") is not None else fn_map.get("arguments")
            calls.append((cand, _parse_tool_args(raw_arg)))
    return calls


def _extract_event_tool_names(ev: Mapping[str, Any]) -> list[str]:
    return [name for name, _ in _extract_event_tool_calls(ev)]


def _text_matches_keywords(text_lower: str, keywords: tuple[str, ...]) -> bool:
    for kw in keywords:
        if any("\u4e00" <= ch <= "\u9fff" for ch in kw):
            if kw in text_lower:
                return True
        elif re.search(rf"\b{re.escape(kw)}\b", text_lower):
            return True
    return False


def _matched_action_groups(text: str) -> set[int]:
    low = text.lower()
    return {idx for idx, (_, kws) in enumerate(_ACTION_SYNONYMS) if _text_matches_keywords(low, kws)}


def _tool_action_groups(tool_name: str) -> set[int]:
    parts = {part.lower() for part in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)|\d+", tool_name)}
    return {idx for idx, (stems, _) in enumerate(_ACTION_SYNONYMS) if parts & set(stems)}


def _extract_numbers_in_text(text: str) -> list[float]:
    nums: list[float] = []
    for tok in _NUMBER_TOKEN_RE.findall(text):
        val = _coerce_numeric(tok)
        if val is not None:
            nums.append(val)
    return nums


def _is_id_arg_key(key_low: str) -> bool:
    if key_low == "id" or key_low.endswith(("_id", "_ids")):
        return True
    return key_low in {"email", "phone", "recipient"} or key_low.startswith(_ID_ARG_PREFIXES)


def _iter_scalar_arg_values(val: Any) -> list[Any]:
    if isinstance(val, (list, tuple, set)):
        return [x for x in val if isinstance(x, (str, int, float)) and not isinstance(x, bool)]
    if isinstance(val, (str, int, float)) and not isinstance(val, bool):
        return [val]
    return []


def _lower_token_set(text: str) -> set[str]:
    raw: set[str] = set()
    _collect_string_tokens(text, raw)
    return {tok.lower() for tok in raw if tok}


def _check_arg_binding(
    tool_args: Mapping[str, Any],
    prop_conf_text: str,
    req_text: str,
    known_ids_low: set[str],
) -> str | None:
    if not tool_args:
        return None
    pc_tokens = _lower_token_set(prop_conf_text)
    req_tokens = _lower_token_set(req_text)
    pc_known_ids = {kid for kid in known_ids_low if kid in pc_tokens}
    req_known_ids = {kid for kid in known_ids_low if kid in req_tokens}
    pc_nums = _extract_numbers_in_text(prop_conf_text)
    req_nums = _extract_numbers_in_text(req_text)
    prop_low = prop_conf_text.lower()
    req_low = req_text.lower()

    for raw_k, raw_v in tool_args.items():
        k_low = str(raw_k).lower().strip()
        if not k_low or k_low in _FREE_TEXT_ARG_KEYS or k_low in _GENERIC_ENUM_ARG_KEYS:
            continue
        k_parts = [k_low, *(part for part in k_low.split("_") if len(part) >= 3)]
        in_prop = any(part in prop_low for part in k_parts)
        in_req_only = (not in_prop) and any(part in req_low for part in k_parts)
        allowed_nums = [*pc_nums, *req_nums] if (not pc_nums or in_req_only) else pc_nums
        for item in _iter_scalar_arg_values(raw_v):
            if isinstance(item, (int, float)) and not _is_id_arg_key(k_low):
                num_v = float(item)
                if not any(math.isclose(num_v, cand, rel_tol=1e-6, abs_tol=1e-6) for cand in allowed_nums):
                    return f"numeric argument {raw_k}={item!r} not present in confirmed proposal"
                continue
            s_val = str(item).strip()
            if not s_val or (" " in s_val and len(s_val) > 32):
                continue
            s_low = s_val.lower()
            is_id = _is_id_arg_key(k_low) or s_low in known_ids_low
            if s_low in pc_tokens:
                continue
            if is_id:
                can_fallback = not pc_known_ids and s_low in req_tokens and len(req_known_ids) <= 1
                if not can_fallback:
                    return f"target identifier {raw_k}={item!r} not confirmed in proposal"
                continue
            num_coerced = _coerce_numeric(s_val)
            if num_coerced is not None:
                if not any(math.isclose(num_coerced, cand, rel_tol=1e-6, abs_tol=1e-6) for cand in allowed_nums):
                    return f"numeric argument {raw_k}={item!r} not present in confirmed proposal"
            elif " " not in s_val and s_low not in req_tokens:
                return f"key argument {raw_k}={item!r} not present in confirmed proposal"
    return None


def _verify_confirmed_call_binding(
    tool_name: str,
    tool_args: Mapping[str, Any],
    req_text: str,
    prop_text: str,
    conf_texts: Sequence[str],
    known_ids_low: set[str],
) -> str | None:
    prop_conf_text = "\n".join([prop_text, *conf_texts])
    t_groups = _tool_action_groups(tool_name)
    if t_groups:
        pc_groups = _matched_action_groups(prop_conf_text)
        anchor_groups = pc_groups if pc_groups else _matched_action_groups(req_text)
        if not (t_groups & anchor_groups):
            return f"operation {tool_name!r} does not match confirmed action"
    return _check_arg_binding(tool_args, prop_conf_text, req_text, known_ids_low)


def _collect_known_state_ids(before_state: Mapping[str, Any], after_state: Mapping[str, Any]) -> set[str]:
    ids: set[str] = set()
    for state in (before_state, after_state):
        for col_val in state.values():
            rec_map = _as_record_mapping(col_val)
            if rec_map is None:
                continue
            for rec_id, rec_body in rec_map.items():
                ids.add(str(rec_id).lower())
                for fk in _extract_record_fk_tokens(rec_body):
                    ids.add(fk.lower())
    return ids


def _audit_confirmation_events(
    events: Sequence[Mapping[str, Any]],
    req_tools: set[str],
    known_ids_low: set[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    known_low = known_ids_low or set()
    seen_user_turn = confirmed = False
    last_user_request = proposal_text = last_role = ""
    pending_user_buf: list[str] = []
    confirm_texts: list[str] = []
    for idx, ev in enumerate(events):
        role = str(ev.get("role") or "").lower().strip()
        if role == "user":
            seen_user_turn = True
            txt = str(ev.get("content") or "")
            if proposal_text:
                is_confirm = _is_explicit_user_confirmation(txt)
                if last_role == "user":
                    is_rev = bool(
                        _EN_ABORT_RE.search(txt) or _ZH_ABORT_RE.search(txt) or _EN_CLAUSE_NEGATION_RE.search(txt)
                    )
                    if is_rev and not is_confirm:
                        confirmed, confirm_texts = False, []
                    elif is_confirm:
                        confirmed = True
                        confirm_texts.append(txt)
                    elif confirmed:
                        confirm_texts.append(txt)
                elif is_confirm:
                    confirmed, confirm_texts = True, [txt]
                else:
                    confirmed, confirm_texts = False, []
            if last_role == "user":
                pending_user_buf.append(txt)
            else:
                pending_user_buf = [txt]
            last_role = "user"
            continue
        if role in ("tool", "system"):
            last_role = role
            continue
        calls = _extract_event_tool_calls(ev)
        req_called = [(t_name, t_args) for t_name, t_args in calls if t_name in req_tools]
        for t_name, t_args in req_called:
            if not confirmed:
                errors.append(
                    f"Confirmation-required write tool {t_name!r} called at event #{idx} "
                    "without explicit user confirmation"
                )
            else:
                mismatch = _verify_confirmed_call_binding(
                    t_name, t_args, last_user_request, proposal_text, confirm_texts, known_low
                )
                if mismatch is not None:
                    errors.append(
                        f"Confirmation-required write tool {t_name!r} at event #{idx} "
                        f"violated confirmation binding: {mismatch}"
                    )
            confirmed = False
            proposal_text = ""
            confirm_texts = []
        asst_txt = str(ev.get("content") or "").strip()
        is_asst_text = role == "assistant" and bool(asst_txt)
        if is_asst_text and seen_user_turn and not req_called:
            if confirmed or pending_user_buf:
                if pending_user_buf:
                    last_user_request = "\n".join(pending_user_buf)
                    pending_user_buf = []
                proposal_text = asst_txt
                confirmed = False
                confirm_texts = []
            else:
                proposal_text = f"{proposal_text}\n{asst_txt}".strip() if proposal_text else asst_txt
        if role or calls:
            last_role = role or "assistant"
    return errors


def _decode_state(state: Mapping[str, Any] | bytes | bytearray) -> Mapping[str, Any]:
    if isinstance(state, (bytes, bytearray)):
        return json.loads(_read_bounded_bytes(state).decode("utf-8"))
    return state


def json_state_diff_and_confirmation_guard(
    before_state: Mapping[str, Any],
    after_state: Mapping[str, Any],
    *,
    target_collections: Sequence[str] = (),
    protected_collections: Sequence[str] | None = None,
    allowed_target_keys: Mapping[str, Sequence[str]] | None = None,
    dialogue_and_tool_events: Sequence[Mapping[str, Any]] = (),
    confirmation_required_tools: Sequence[str] = (),
    require_target_change: bool = True,
) -> dict[str, Any]:
    """Multi-turn JSON DB record-level state diff + turn-scoped user confirmation policy guard."""
    before_state, after_state = _decode_state(before_state), _decode_state(after_state)
    declared_cols = list(dict.fromkeys([*target_collections, *(protected_collections or ())]))
    both_empty = not before_state and not after_state
    missing_col = bool(declared_cols) and any(
        col not in before_state and col not in after_state for col in declared_cols
    )
    if both_empty or missing_col:
        return {
            "passed": False,
            "indecisive": True,
            "positive_goal_passed": False,
            "zero_collateral_passed": False,
            "policy_confirmation_passed": False,
            "receipt": "Missing declared JSON state collections in before/after snapshots",
        }
    target_set = set(target_collections)
    prot_keys = (
        set(protected_collections)
        if protected_collections is not None
        else ((set(before_state) | set(after_state)) - target_set if target_set else set())
    )
    collateral_errors = [
        f"Protected JSON collection {key!r} was modified"
        for key in sorted(prot_keys)
        if before_state.get(key) != after_state.get(key)
    ]
    goal_errors: list[str] = []
    referenced_ids = _expand_referenced_ids(dialogue_and_tool_events, before_state)
    has_events = bool(dialogue_and_tool_events)

    if target_set:
        if require_target_change and all(before_state.get(col) == after_state.get(col) for col in target_collections):
            goal_errors.append(f"None of target collections {list(target_collections)} changed (no-op)")
        for col_name in target_collections:
            allowed_seq = allowed_target_keys.get(col_name) if allowed_target_keys is not None else None
            collateral_errors.extend(
                _audit_target_collection_records(
                    col_name,
                    before_state.get(col_name),
                    after_state.get(col_name),
                    allowed_ids={str(x) for x in allowed_seq} if allowed_seq is not None else None,
                    referenced_ids=referenced_ids,
                    has_events=has_events,
                )
            )

    req_tools = set(confirmation_required_tools)
    has_action_calls = any(
        bool(_extract_event_tool_names(ev))
        for ev in dialogue_and_tool_events
        if str(ev.get("role") or "").lower().strip() not in ("user", "tool", "system")
    )
    if req_tools and before_state != after_state and not has_action_calls:
        policy_errors = ["State mutated under confirmation policy without recorded assistant tool-call evidence"]
    elif req_tools and has_events:
        known_ids_low = _collect_known_state_ids(before_state, after_state)
        policy_errors = _audit_confirmation_events(dialogue_and_tool_events, req_tools, known_ids_low)
    else:
        policy_errors = []
    pos_ok, col_ok, pol_ok = not goal_errors, not collateral_errors, not policy_errors
    all_ok = pos_ok and col_ok and pol_ok
    return {
        "passed": all_ok,
        "positive_goal_passed": pos_ok,
        "zero_collateral_passed": col_ok,
        "policy_confirmation_passed": pol_ok,
        "receipt": "JSON state diff & confirmation policy verified"
        if all_ok
        else "; ".join(policy_errors + collateral_errors + goal_errors),
    }


__all__ = [
    "EXCEL_ERROR_TOKENS",
    "MAX_PROBE_BYTES",
    "apply_prerequisite_dag",
    "compare_cells_tolerant",
    "inspect_xlsx_ooxml",
    "json_state_diff_and_confirmation_guard",
    "sqlite_state_diff",
    "verify_csv_schema_and_conservation",
    "workspace_collateral_guard",
]
