# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fixed, trusted probe bindings. Manifest data cannot name import paths."""

import math
import sqlite3
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from types import MappingProxyType
from xml.etree import ElementTree


@dataclass(frozen=True)
class Probe:
    run: Callable
    formats: tuple[tuple[str, ...], ...]
    required: frozenset[str]
    optional: frozenset[str]

    def execute(self, item, params, values, *, deadline):
        """Keep malformed inputs and late results out of the score. The outer evaluator owns cancellation."""
        if time.monotonic() >= deadline:
            return check_result(item, "error", "Probe budget exhausted")
        try:
            result = self.run(item, params, values)
        except (
            ValueError,
            TypeError,
            LookupError,
            OSError,
            ArithmeticError,
            sqlite3.Error,
            zipfile.BadZipFile,
            ElementTree.ParseError,
        ) as exc:
            return check_result(item, "error", f"Probe failed: {exc.__class__.__name__}")
        if time.monotonic() >= deadline:
            return check_result(item, "error", "Probe budget exhausted")
        if not _valid_result(item, result):
            return check_result(item, "error", "Invalid probe verdict")
        return result

    def validate(self, params, refs):
        if not any(len(shape) == len(refs) for shape in self.formats):
            raise ValueError("Probe evidence count mismatch")
        if params.get("confirmation_required_tools") and len(refs) != 3:
            raise ValueError("Confirmation requires event evidence")
        for key in ("min_rows", "min_non_empty", "min_formulas"):
            value = params.get(key, 0)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"Invalid nonnegative count: {key}")
        for key in ("forbid_errors", "require_target_change"):
            if not isinstance(params.get(key, True), bool):
                raise ValueError(f"Expected boolean: {key}")
        _validate_collections(params)
        sums = params.get("expected_column_sums", {})
        if not isinstance(sums, dict):
            raise ValueError("Expected a mapping of column sums")
        for pair in sums.values():
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("Expected a sum and tolerance pair")
            if not all(_finite_number(v) for v in pair) or pair[1] < 0:
                raise ValueError("Invalid sum or tolerance")


def _valid_result(item, result):
    if not isinstance(result, dict) or result.get("criterion_id") != item.get("id"):
        return False
    if result.get("evidence_refs") != item.get("evidence") or not isinstance(result.get("reason"), str):
        return False
    status, score = result.get("status"), result.get("score")
    if status in ("unknown", "error"):
        return score is None
    return status in ("pass", "fail") and _finite_number(score) and score == float(status == "pass")


def _validate_collections(params):
    names = (
        "unique_key_columns",
        "allowed_modified_rel_paths",
        "target_collections",
        "protected_collections",
        "confirmation_required_tools",
        "free_form_fields",
        "ignore_columns",
    )
    for key in names:
        values = params.get(key, [])
        if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError(f"Expected a list of names: {key}")
    for key in ("sheet", "pk_column"):
        if key in params and (not isinstance(params.get(key), str) or not params.get(key).strip()):
            raise ValueError(f"Invalid name: {key}")
    allowed = params.get("allowed_source_ids", {})
    if not isinstance(allowed, dict) or any(not isinstance(v, list) for v in allowed.values()):
        raise ValueError("Expected per-column source ID lists")


def _finite_number(value):
    try:
        return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)
    except OverflowError:
        return False


def check_result(item, status, reason, score=None, refs=None):
    criterion_id = item.get("id")
    evidence_refs = item.get("evidence") if refs is None else refs
    if not criterion_id or evidence_refs is None:
        raise ValueError("Check result requires a criterion ID and evidence references")
    return dict(
        criterion_id=criterion_id,
        status=status,
        score=score,
        reason=reason,
        evidence_refs=list(evidence_refs),
    )


def _workbook(item, params, values):
    from . import probes as kb_probes

    raw_val = values[0]
    if not isinstance(raw_val, (bytes, bytearray)):
        raise ValueError("xlsx_workbook_probe requires raw_bytes evidence")
    wb = kb_probes.inspect_xlsx_ooxml(raw_val)
    sheet_query = params.get("sheet")
    if sheet_query is not None:
        resolver = wb.get("resolve_sheet")
        target_sh = resolver(str(sheet_query)) if callable(resolver) else None
        if target_sh is None:
            return check_result(item, "fail", f"Required worksheet {sheet_query!r} missing", 0.0)
        target_sheets = [target_sh]
    else:
        sheets_map = wb.get("sheets") or {}
        target_sheets = list(sheets_map.values())
    err_cells = []
    formula_cnt = 0
    non_empty_cnt = 0
    for sh in target_sheets:
        err_cells.extend(sh.get("error_cells") or ())
        formula_cnt += len(sh.get("formula_cells") or ())
        non_empty_cnt += int(sh.get("non_empty_count") or 0)
    if params.get("forbid_errors", True) and err_cells:
        return check_result(item, "fail", f"Excel formula error cells detected: {err_cells[:5]}", 0.0)
    min_non_empty = int(params.get("min_non_empty", 1))
    if non_empty_cnt < min_non_empty:
        return check_result(item, "fail", f"Expected >= {min_non_empty} non-empty cells, got {non_empty_cnt}", 0.0)
    min_formulas = int(params.get("min_formulas", 0))
    if formula_cnt < min_formulas:
        return check_result(item, "fail", f"Expected >= {min_formulas} dynamic formula(s), got {formula_cnt}", 0.0)
    return check_result(item, "pass", f"Workbook valid ({formula_cnt} formula(s), {non_empty_cnt} cells)", 1.0)


def _csv(item, params, values):
    from . import probes as kb_probes

    raw_csv = values[0].encode("utf-8") if isinstance(values[0], str) else values[0]
    if not isinstance(raw_csv, (bytes, bytearray)):
        raise ValueError("csv_schema_conservation requires raw_bytes or text evidence")
    src_ids_raw = params.get("allowed_source_ids")
    src_ids = {k: set(v) for k, v in src_ids_raw.items()} if isinstance(src_ids_raw, dict) else None
    col_sums_raw = params.get("expected_column_sums")
    col_sums = (
        {k: (float(v[0]), float(v[1])) for k, v in col_sums_raw.items()} if isinstance(col_sums_raw, dict) else None
    )
    ok, msg = kb_probes.verify_csv_schema_and_conservation(
        raw_csv,
        required_columns=params.get("required_columns") or (),
        min_rows=int(params.get("min_rows", 1)),
        unique_key_columns=params.get("unique_key_columns") or (),
        allowed_source_ids=src_ids,
        expected_column_sums=col_sums,
    )
    return check_result(item, "pass" if ok else "fail", msg, float(ok))


def _sqlite(item, params, values):
    from . import probes as kb_probes

    if not isinstance(values[0], (bytes, bytearray)) or not isinstance(values[1], (bytes, bytearray)):
        raise ValueError("sqlite_state_diff requires two raw_bytes evidences")
    diff_res = kb_probes.sqlite_state_diff(
        values[0],
        values[1],
        target_table=str(params.get("target_table") or ""),
        expected_added_rows=params.get("expected_added_rows") or (),
        expected_removed_pks=params.get("expected_removed_pks") or (),
        pk_column=str(params.get("pk_column", "id")),
        free_form_fields=params.get("free_form_fields") or (),
        ignore_columns=params.get("ignore_columns") or (),
    )
    ok = bool(diff_res.get("passed"))
    return check_result(item, "pass" if ok else "fail", str(diff_res.get("receipt") or ""), float(ok))


def _workspace(item, params, values):
    from . import probes as kb_probes

    if not isinstance(values[0], dict) or not isinstance(values[1], dict):
        raise ValueError("workspace_collateral_guard requires two JSON manifest mappings")
    ok, msg = kb_probes.workspace_collateral_guard(
        values[0],
        values[1],
        allowed_modified_rel_paths=params.get("allowed_modified_rel_paths") or (),
    )
    return check_result(item, "pass" if ok else "fail", msg, float(ok))


def _confirmation(item, params, values):
    from . import probes as kb_probes

    events_val = values[2] if len(values) == 3 else ()
    if isinstance(events_val, (bytes, bytearray)):
        from .checks import strict_json

        events_val = strict_json(bytes(events_val).decode("utf-8"))
    if not isinstance(events_val, (list, tuple)):
        raise ValueError("Dialogue events evidence must be a JSON array")
    req_change = params.get("require_target_change", True)
    if not isinstance(req_change, bool):
        raise ValueError("require_target_change must be a boolean")
    guard_res = kb_probes.json_state_diff_and_confirmation_guard(
        values[0],
        values[1],
        target_collections=params.get("target_collections") or (),
        protected_collections=params.get("protected_collections"),
        allowed_target_keys=params.get("allowed_target_keys"),
        dialogue_and_tool_events=events_val,
        confirmation_required_tools=params.get("confirmation_required_tools") or (),
        require_target_change=req_change,
    )
    if guard_res.get("indecisive"):
        return check_result(item, "unknown", str(guard_res.get("receipt") or ""), None)
    ok = bool(guard_res.get("passed"))
    return check_result(item, "pass" if ok else "fail", str(guard_res.get("receipt") or ""), float(ok))


PROBES = MappingProxyType(
    {
        "xlsx_workbook_probe": Probe(
            _workbook,
            (("raw_bytes",),),
            frozenset(),
            frozenset({"sheet", "min_formulas", "forbid_errors", "min_non_empty"}),
        ),
        "csv_schema_conservation": Probe(
            _csv,
            (("raw_bytes",), ("text",)),
            frozenset({"required_columns"}),
            frozenset({"min_rows", "unique_key_columns", "allowed_source_ids", "expected_column_sums"}),
        ),
        "sqlite_state_diff": Probe(
            _sqlite,
            (("raw_bytes", "raw_bytes"),),
            frozenset({"target_table"}),
            frozenset(
                {"expected_added_rows", "expected_removed_pks", "pk_column", "free_form_fields", "ignore_columns"}
            ),
        ),
        "workspace_collateral_guard": Probe(
            _workspace,
            (("json", "json"),),
            frozenset(),
            frozenset({"allowed_modified_rel_paths"}),
        ),
        "json_state_confirmation_guard": Probe(
            _confirmation,
            (("json", "json"), ("json", "json", "json")),
            frozenset(),
            frozenset(
                {
                    "target_collections",
                    "protected_collections",
                    "allowed_target_keys",
                    "confirmation_required_tools",
                    "require_target_change",
                }
            ),
        ),
    }
)
