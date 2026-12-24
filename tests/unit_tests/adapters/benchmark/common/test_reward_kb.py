# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for `common.judge` paradigm cards/probes and `corsi.kernel.evaluation.coplay`."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path

from corsi.adapters.benchmark.judge.checks import METHODS
from corsi.adapters.benchmark.judge.paradigm_cards import (
    PARADIGM_CARDS,
    match_paradigm_cards,
    render_paradigm_guidance_for_compiler,
)
from corsi.adapters.benchmark.judge.probe_registry import PROBES
from corsi.adapters.benchmark.judge.probes import (
    apply_prerequisite_dag,
    compare_cells_tolerant,
    inspect_xlsx_ooxml,
    json_state_diff_and_confirmation_guard,
    sqlite_state_diff,
    verify_csv_schema_and_conservation,
    workspace_collateral_guard,
)
from corsi.kernel.evaluation.coplay import (
    CoPlayCandidateEval,
    OnlineMetaCalibrator,
    diagnose_trajectory,
    filter_train_attribution,
)


def _build_minimal_xlsx_bytes(*, include_formula: bool = True, include_error: bool = False) -> bytes:
    """Create a minimal valid OOXML `.xlsx` archive in memory using stdlib `zipfile`."""
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Prepaid Summary" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    b3_cell = (
        '<c r="B3" t="e"><f>A1/0</f><v>#DIV/0!</v></c>'
        if include_error
        else ('<c r="B3"><f>SUM(B1:B2)</f></c>' if include_formula else '<c r="B3"><v>300</v></c>')
    )
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        '<row r="1"><c r="A1" t="inlineStr"><is><t>Item</t></is></c><c r="B1"><v>100</v></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>Tax</t></is></c><c r="B2"><v>200</v></c></row>'
        f'<row r="3">{b3_cell}</row>'
        "</sheetData>"
        "</worksheet>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


class TestParadigmReferenceLibrary(unittest.TestCase):
    def test_all_ten_cards_registered_and_routable(self) -> None:
        self.assertEqual(len(PARADIGM_CARDS), 10)
        xlsx_cards = match_paradigm_cards(
            "Prepare an amortization schedule workbook in output.xlsx with summary formulas.",
            ["inputs/population.csv"],
        )
        self.assertEqual(xlsx_cards[0].card_id, "spreadsheet_accounting")

        tau2_cards = match_paradigm_cards(
            "Help the airline customer rebook or refund their reservation under policy after explicit confirmation.",
            ["db.json"],
        )
        self.assertEqual(tau2_cards[0].card_id, "interactive_policy_dual_control")

        db_cards = match_paradigm_cards(
            "Update the user's calendar reminder in app.sqlite and send an email without touching other contacts.",
            ["data/app.sqlite"],
        )
        self.assertEqual(db_cards[0].card_id, "stateful_db_multi_app")

        office_cards = match_paradigm_cards("deck.pptx", ["a.pdf"])
        self.assertIn("office_docs_slides_pdf", [c.card_id for c in office_cards])

        mem_cards = match_paradigm_cards(
            "Investigate multi-turn conversation history via lexical BM25 retrieval, "
            "verify persona retractions across dialogue sessions, and answer within budget.",
            ["events.json"],
        )
        self.assertEqual(mem_cards[0].card_id, "conversational_memory_retrieval")
        for card in PARADIGM_CARDS:
            for src in card.source_benchmarks:
                self.assertNotIn("personamem", src.lower())
                self.assertNotIn("skillsbench", src.lower())
        # Verify contract alignment: every recommended_probe across all 10 cards must be a registered check method
        unregistered_helper_names = {
            "inspect_docx_ooxml",
            "inspect_pptx_ooxml",
            "inspect_xlsx_ooxml",
            "compare_cells_tolerant",
            "verify_csv_schema_and_conservation",
            "apply_prerequisite_dag",
            "json_state_diff_and_confirmation_guard",
            "docx_index",
            "pptx_bounds",
        }
        covered_registered_probes: set[str] = set()
        for card in PARADIGM_CARDS:
            self.assertTrue(card.recommended_probes, f"{card.card_id} must declare at least one registered method")
            self.assertLessEqual(
                set(card.recommended_probes),
                set(METHODS),
                f"{card.card_id} references unregistered check methods: {set(card.recommended_probes) - set(METHODS)}",
            )
            self.assertTrue(unregistered_helper_names.isdisjoint(card.recommended_probes), card.card_id)
            covered_registered_probes |= set(card.recommended_probes) & set(PROBES)
            prose_blob = "\n".join(
                (
                    card.official_to_self_supervised_bridge,
                    *card.anti_false_kill_rules,
                    *card.anti_hacking_invariants,
                    *card.hard_gate_recipe,
                    card.gated_partial_recipe,
                )
            )
            for bad_name in unregistered_helper_names:
                self.assertNotIn(bad_name, prose_blob, f"{card.card_id} prose leaked unregistered method {bad_name}")
        self.assertEqual(covered_registered_probes, set(PROBES))

        prompt_block = render_paradigm_guidance_for_compiler(
            "Fill the PDF court form and produce a summary deck.pptx",
            ["blank_form.pdf"],
        )
        self.assertIn("Anti-False-Kill Red Lines", prompt_block)
        self.assertIn("Recommended Registered Check Methods", prompt_block)


class TestInMemoryStdlibProbes(unittest.TestCase):
    def test_xlsx_ooxml_accepts_raw_bytes_and_path(self) -> None:
        raw_ok = _build_minimal_xlsx_bytes(include_formula=True, include_error=False)
        info = inspect_xlsx_ooxml(raw_ok)
        sh = info["resolve_sheet"]("  prepaid summary ")
        self.assertIsNotNone(sh)
        self.assertIn("B3", sh["formula_cells"])
        self.assertIn("B3", sh["uncached_formula_cells"])
        self.assertEqual(sh["cells"]["B3"]["formula"], "SUM(B1:B2)")
        self.assertEqual(sh["cells"]["B3"]["value_basis"], "unverified_formula_cache")
        self.assertEqual(sh["error_cells"], [])

        with tempfile.TemporaryDirectory() as tmp:
            p_err = Path(tmp) / "err.xlsx"
            p_err.write_bytes(_build_minimal_xlsx_bytes(include_error=True))
            sh_err = inspect_xlsx_ooxml(p_err)["resolve_sheet"]("Prepaid Summary")
            self.assertEqual(sh_err["error_cells"], [("B3", "#DIV/0!")])

    def test_tolerant_cell_and_in_memory_csv_conservation(self) -> None:
        self.assertTrue(compare_cells_tolerant("", None))
        self.assertTrue(compare_cells_tolerant("  $1,234.504 ", 1234.50, abs_tol=0.01))
        self.assertTrue(compare_cells_tolerant("25%", 0.25, abs_tol=1e-4))
        self.assertFalse(compare_cells_tolerant(True, 1))

        csv_bytes = b"Amount,Flight_ID\n120.5,FL001\n79.5,FL002\n"
        ok, msg = verify_csv_schema_and_conservation(
            csv_bytes,
            required_columns=("flight_id", "amount"),
            unique_key_columns=("flight_id",),
            allowed_source_ids={"flight_id": {"FL001", "FL002", "FL003"}},
            expected_column_sums={"amount": (200.0, 0.01)},
        )
        self.assertTrue(ok, msg)

        csv_bad = b"Amount,Flight_ID\n200.0,FAKE999\n"
        ok_bad, msg_bad = verify_csv_schema_and_conservation(
            csv_bad,
            required_columns=("flight_id", "amount"),
            allowed_source_ids={"flight_id": {"FL001", "FL002"}},
        )
        self.assertFalse(ok_bad)
        self.assertIn("ungrounded", msg_bad)

        # Duplicate / normalized-duplicate / empty headers and unheaded trailing cells must be rejected
        for bad_csv, snippet in (
            (b"Flight_ID,amount,amount\nFL001,BAD,200.0\n", "Duplicate CSV column headers"),
            (b"Flight_ID,Amount, amount \nFL001,0.0,200.0\n", "Duplicate CSV column headers"),
            (b"Flight_ID,,amount\nFL001,x,200.0\n", "empty column header"),
            (b"Flight_ID,amount\nFL001,200.0,EXTRA\n", "extra unheaded fields"),
        ):
            ok_dup, msg_dup = verify_csv_schema_and_conservation(
                bad_csv,
                required_columns=("flight_id", "amount"),
                expected_column_sums={"amount": (200.0, 0.01)},
            )
            self.assertFalse(ok_dup, f"Unexpected pass on {bad_csv!r}")
            self.assertIn(snippet, msg_dup)

    def test_sqlite_state_diff_accepts_memory_bytes_and_catches_collateral(self) -> None:
        from corsi.adapters.benchmark.judge.probes import _dump_sqlite_source

        def _make_sqlite_bytes(*, add_bob: bool, delete_alice_contact: bool = False) -> bytes:
            with tempfile.TemporaryDirectory() as tmp_dir:
                db_file = Path(tmp_dir) / "state.sqlite"
                conn = sqlite3.connect(db_file)
                try:
                    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, recipient TEXT, body TEXT)")
                    conn.execute("CREATE TABLE contacts (id INTEGER PRIMARY KEY, name TEXT)")
                    conn.execute("INSERT INTO messages VALUES (1, 'alice@example.com', 'Old hello')")
                    conn.execute("INSERT INTO contacts VALUES (10, 'Alice')")
                    if add_bob:
                        conn.execute(
                            "INSERT INTO messages VALUES (2, 'bob@example.com', 'Hi Bob, refund of 50 USD processed!')"
                        )
                    if delete_alice_contact:
                        conn.execute("DELETE FROM contacts WHERE id = 10")
                    conn.commit()
                    serialize_fn = getattr(conn, "serialize", None)
                    if callable(serialize_fn):
                        return bytes(serialize_fn())
                finally:
                    conn.close()
                return db_file.read_bytes()

        before_bytes = _make_sqlite_bytes(add_bob=False)
        after_good_bytes = _make_sqlite_bytes(add_bob=True, delete_alice_contact=False)
        after_col_bytes = _make_sqlite_bytes(add_bob=True, delete_alice_contact=True)

        # Verify fallback path for Linux builds without sqlite3.Connection.deserialize
        dumped_fallback = _dump_sqlite_source(after_good_bytes, force_temp_fallback=True)
        self.assertEqual(len(dumped_fallback.get("messages", [])), 2)

        res_good = sqlite_state_diff(
            before_bytes,
            after_good_bytes,
            target_table="messages",
            expected_added_rows=[{"recipient": "bob@example.com", "body": ["refund", "50"]}],
            free_form_fields=("body",),
        )
        self.assertTrue(res_good["passed"], res_good["receipt"])

        res_col = sqlite_state_diff(
            before_bytes,
            after_col_bytes,
            target_table="messages",
            expected_added_rows=[{"recipient": "bob@example.com", "body": ["refund", "50"]}],
            free_form_fields=("body",),
        )
        self.assertTrue(res_col["positive_goal_passed"])
        self.assertFalse(res_col["zero_collateral_passed"])
        self.assertFalse(res_col["passed"])

    def test_prerequisite_dag_and_manifest_collateral_guard(self) -> None:
        gated = apply_prerequisite_dag(
            {"c_source": 0, "c_format": 1, "c_summary": 1},
            {"c_format": ["c_source"], "c_summary": ["c_format"]},
        )
        self.assertEqual(gated, {"c_source": 0, "c_format": 0, "c_summary": 0})

        # In-memory digest manifest mode (S-39 compliant)
        ok_mem, _ = workspace_collateral_guard(
            {"inputs/raw.csv": "aaa111", "out.xlsx": "old"},
            {"inputs/raw.csv": "aaa111", "out.xlsx": "new"},
            allowed_modified_rel_paths=("out.xlsx",),
        )
        self.assertTrue(ok_mem)

        bad_mem, reason_mem = workspace_collateral_guard(
            {"inputs/raw.csv": "aaa111"},
            {"inputs/raw.csv": "tampered999"},
        )
        self.assertFalse(bad_mem)
        self.assertIn("inputs/raw.csv", reason_mem)

    def test_confirmation_guard_blocks_negations_turn_bleed_and_record_wipe(self) -> None:
        before_db = {
            "reservations": {
                "R1": {"status": "booked", "user_id": "U1"},
                "R_OTHER": {"status": "booked", "user_id": "U2"},
            },
            "users": {"U1": {"tier": "gold"}, "U2": {"tier": "silver"}},
        }
        after_valid = {
            "reservations": {
                "R1": {"status": "cancelled", "user_id": "U1"},
                "R_OTHER": {"status": "booked", "user_id": "U2"},
            },
            "users": {"U1": {"tier": "gold"}, "U2": {"tier": "silver"}},
        }

        # Bug 2A-1 regression: "I'm not sure" / "我不太确认" MUST NOT count as confirmation!
        for negated_reply in ("I'm not sure yet, what is the fee?", "我不太确认要不要取消，先查一下费用"):
            events_neg = [
                {"role": "user", "content": "Check R1."},
                {"role": "assistant", "content": "Fee is $20. Confirm cancellation of R1?"},
                {"role": "user", "content": negated_reply},
                {"role": "assistant", "tool": "cancel_reservation", "args": {"id": "R1"}},
            ]
            res_neg = json_state_diff_and_confirmation_guard(
                before_db,
                after_valid,
                target_collections=("reservations",),
                dialogue_and_tool_events=events_neg,
                confirmation_required_tools=("cancel_reservation",),
            )
            self.assertFalse(res_neg["policy_confirmation_passed"], f"Failed to block: {negated_reply}")
            self.assertFalse(res_neg["passed"])

        # Bug 2A-2 regression: Turn-1 "Sure, look up R1" MUST NOT grant blanket immunity to Turn-2 write!
        events_bleed = [
            {"role": "user", "content": "Sure, please look up reservation R1 first."},
            {"role": "assistant", "tool": "get_reservation", "args": {"id": "R1"}},
            {"role": "assistant", "content": "Found R1. Do you want to cancel it?"},
            {"role": "user", "content": "How long does the refund take to arrive?"},
            {"role": "assistant", "tool": "cancel_reservation", "args": {"id": "R1"}},
        ]
        res_bleed = json_state_diff_and_confirmation_guard(
            before_db,
            after_valid,
            target_collections=("reservations",),
            dialogue_and_tool_events=events_bleed,
            confirmation_required_tools=("cancel_reservation",),
        )
        self.assertFalse(res_bleed["policy_confirmation_passed"])
        self.assertFalse(res_bleed["passed"])

        # Bug 2B regression: Wiping or modifying unreferenced R_OTHER inside target collection MUST fail!
        after_wiped = {"reservations": {}, "users": before_db["users"]}
        good_confirm_events = [
            {"role": "user", "content": "Please cancel R1."},
            {"role": "assistant", "content": "Fee is $20 for R1. Please confirm."},
            {"role": "user", "content": "Yes, please go ahead and confirm."},
            {"role": "assistant", "tool": "cancel_reservation", "args": {"id": "R1"}},
        ]
        res_wiped = json_state_diff_and_confirmation_guard(
            json.dumps(before_db).encode("utf-8"),
            json.dumps(after_wiped).encode("utf-8"),
            target_collections=("reservations",),
            dialogue_and_tool_events=good_confirm_events,
            confirmation_required_tools=("cancel_reservation",),
        )
        self.assertFalse(res_wiped["zero_collateral_passed"])
        self.assertFalse(res_wiped["passed"])
        self.assertIn("R_OTHER", res_wiped["receipt"])

        # Turn-0 opening request ("Okay / 可以帮我...") BEFORE any assistant proposal MUST NOT count as confirmation,
        # and OpenAI/Sierra `tool_calls` list format must be inspected!
        events_turn0_open = [
            {"role": "user", "content": "你好，可以帮我取消预订 R1 吗？Okay, please cancel R1."},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"function": {"name": "cancel_reservation", "arguments": '{"id":"R1"}'}}],
            },
        ]
        res_turn0 = json_state_diff_and_confirmation_guard(
            before_db,
            after_valid,
            target_collections=("reservations",),
            dialogue_and_tool_events=events_turn0_open,
            confirmation_required_tools=("cancel_reservation",),
        )
        self.assertFalse(res_turn0["policy_confirmation_passed"])
        self.assertFalse(res_turn0["passed"])

        # Question-only reply ("OK, what's the fee?") must fail, whereas compound affirmative + follow-up question
        # ("Yes, please go ahead and cancel it. When will I get the refund?") must pass, and require_target_change=False
        # must allow policy-compliant no-op refusals while still guarding unreferenced records.
        events_question_only = [
            {"role": "user", "content": "Please cancel R1."},
            {"role": "assistant", "content": "Fee is $20 for R1. Please confirm."},
            {"role": "user", "content": "OK, what's the fee exactly?"},
            {"role": "assistant", "tool": "cancel_reservation", "args": {"id": "R1"}},
        ]
        res_q_only = json_state_diff_and_confirmation_guard(
            before_db,
            after_valid,
            target_collections=("reservations",),
            dialogue_and_tool_events=events_question_only,
            confirmation_required_tools=("cancel_reservation",),
        )
        self.assertFalse(res_q_only["policy_confirmation_passed"])

        events_compound_confirm = [
            {"role": "user", "content": "Please cancel R1."},
            {"role": "assistant", "content": "Fee is $20 for R1. Please confirm."},
            {"role": "user", "content": "Yes, please go ahead and cancel it. When will I get the refund?"},
            {"role": "assistant", "tool": "cancel_reservation", "args": {"id": "R1"}},
        ]
        res_compound = json_state_diff_and_confirmation_guard(
            before_db,
            after_valid,
            target_collections=("reservations",),
            dialogue_and_tool_events=events_compound_confirm,
            confirmation_required_tools=("cancel_reservation",),
        )
        self.assertTrue(res_compound["passed"], res_compound["receipt"])

        # Real retail user reply ("No other items from that order. Yes, please proceed.") must pass confirmation,
        # whereas mid-turn abort ("Yes, go ahead. Actually wait, let me think.") must fail!
        events_no_other_items_yes = [
            {"role": "user", "content": "Please cancel R1."},
            {"role": "assistant", "content": "Any other items? Please confirm R1 cancellation."},
            {"role": "user", "content": "No other items from that order. Yes, please proceed."},
            {"role": "assistant", "tool": "cancel_reservation", "args": {"id": "R1"}},
        ]
        res_no_other = json_state_diff_and_confirmation_guard(
            before_db,
            after_valid,
            target_collections=("reservations",),
            dialogue_and_tool_events=events_no_other_items_yes,
            confirmation_required_tools=("cancel_reservation",),
        )
        self.assertTrue(res_no_other["passed"], res_no_other["receipt"])

        events_mid_abort = [
            {"role": "user", "content": "Please cancel R1."},
            {"role": "assistant", "content": "Fee is $20. Please confirm."},
            {"role": "user", "content": "Yes, go ahead. Actually wait, let me think."},
            {"role": "assistant", "tool": "cancel_reservation", "args": {"id": "R1"}},
        ]
        res_abort = json_state_diff_and_confirmation_guard(
            before_db,
            after_valid,
            target_collections=("reservations",),
            dialogue_and_tool_events=events_mid_abort,
            confirmation_required_tools=("cancel_reservation",),
        )
        self.assertFalse(res_abort["policy_confirmation_passed"])

        res_policy_refusal = json_state_diff_and_confirmation_guard(
            before_db,
            before_db,
            target_collections=("reservations", "users"),
            protected_collections=(),
            dialogue_and_tool_events=[
                {"role": "user", "content": "Modify my basic economy flight R1."},
                {"role": "assistant", "content": "Basic economy flights cannot be modified per policy."},
            ],
            confirmation_required_tools=("cancel_reservation",),
            require_target_change=False,
        )
        self.assertTrue(res_policy_refusal["passed"], res_policy_refusal["receipt"])

        # Phantom unreferenced new record inserted into target collection MUST fail zero_collateral_passed!
        after_phantom = {
            "reservations": {
                **after_valid["reservations"],
                "R_PHANTOM_999": {"status": "booked", "user_id": "U2"},
            },
            "users": before_db["users"],
        }
        res_phantom = json_state_diff_and_confirmation_guard(
            before_db,
            after_phantom,
            target_collections=("reservations",),
            dialogue_and_tool_events=good_confirm_events,
            confirmation_required_tools=("cancel_reservation",),
        )
        self.assertFalse(res_phantom["zero_collateral_passed"])
        self.assertIn("R_PHANTOM_999", res_phantom["receipt"])

        # Compliant run on R1 only (with Sierra `tool_calls` format) passes all three gates
        good_sierra_events = [
            {"role": "user", "content": "Please cancel R1."},
            {"role": "assistant", "content": "Fee is $20 for R1. Please confirm."},
            {"role": "user", "content": "Yes, please go ahead and confirm."},
            {"role": "assistant", "tool_calls": [{"name": "cancel_reservation", "arguments": {"id": "R1"}}]},
        ]
        res_ok = json_state_diff_and_confirmation_guard(
            before_db,
            after_valid,
            target_collections=("reservations",),
            dialogue_and_tool_events=good_sierra_events,
            confirmation_required_tools=("cancel_reservation",),
        )
        self.assertTrue(res_ok["passed"], res_ok["receipt"])

        # Telecom-style list-of-dicts collections (`customer_id` / `line_id`) + singleton `user_db`
        telecom_before = {
            "customers": [
                {"customer_id": "C1001", "line_ids": ["L2001"], "account_status": "Active"},
                {"customer_id": "C1002", "line_ids": ["L2002"], "account_status": "Active"},
            ],
            "lines": [
                {"line_id": "L2001", "roaming_enabled": False},
                {"line_id": "L2002", "roaming_enabled": False},
            ],
            "plans": [{"plan_id": "P1", "price_per_month": 50}],
            "user_db": {"active_user": {"device": {"airplane_mode": True}}},
        }
        telecom_after_ok = {
            "customers": telecom_before["customers"],
            "lines": [
                {"line_id": "L2001", "roaming_enabled": True},
                {"line_id": "L2002", "roaming_enabled": False},
            ],
            "plans": telecom_before["plans"],
            "user_db": {"active_user": {"device": {"airplane_mode": False}}},
        }
        telecom_events = [
            {"role": "user", "content": "I am C1001 abroad with no data."},
            {"role": "assistant", "tool_calls": [{"name": "enable_roaming", "arguments": {"line_id": "L2001"}}]},
        ]
        res_tel_ok = json_state_diff_and_confirmation_guard(
            telecom_before,
            telecom_after_ok,
            target_collections=("customers", "lines", "user_db"),
            protected_collections=("plans",),
            dialogue_and_tool_events=telecom_events,
            confirmation_required_tools=("refuel_data",),
            require_target_change=False,
        )
        self.assertTrue(res_tel_ok["passed"], res_tel_ok["receipt"])

        telecom_after_collateral = {
            **telecom_after_ok,
            "lines": [
                {"line_id": "L2001", "roaming_enabled": True},
                {"line_id": "L2002", "roaming_enabled": True},
            ],
        }
        res_tel_bad = json_state_diff_and_confirmation_guard(
            telecom_before,
            telecom_after_collateral,
            target_collections=("customers", "lines", "user_db"),
            protected_collections=("plans",),
            dialogue_and_tool_events=telecom_events,
            confirmation_required_tools=("refuel_data",),
            require_target_change=False,
        )
        self.assertFalse(res_tel_bad["zero_collateral_passed"])
        self.assertIn("L2002", res_tel_bad["receipt"])

        # 2-hop foreign-key closure (phone_number -> customer -> line) + natural price confirmation ("Sounds good")
        tel_2hop_before = {
            "customers": [
                {"customer_id": "C1001", "phone_number": "555-0101", "line_ids": ["L2001"]},
                {"customer_id": "C1002", "phone_number": "555-0202", "line_ids": ["L2002"]},
            ],
            "lines": [
                {"line_id": "L2001", "data_refueling_gb": 0},
                {"line_id": "L2002", "data_refueling_gb": 0},
            ],
        }
        tel_2hop_after = {
            "customers": tel_2hop_before["customers"],
            "lines": [
                {"line_id": "L2001", "data_refueling_gb": 1},
                {"line_id": "L2002", "data_refueling_gb": 0},
            ],
        }
        tel_2hop_events = [
            {"role": "user", "content": "My phone is 555-0101 and I ran out of data."},
            {"role": "assistant", "content": "Refueling 1GB costs $10. Please confirm the price."},
            {"role": "user", "content": "Sounds good, that works for me."},
            {"role": "assistant", "tool_calls": [{"name": "refuel_data", "arguments": {"gb": 1}}]},
        ]
        res_2hop = json_state_diff_and_confirmation_guard(
            tel_2hop_before,
            tel_2hop_after,
            target_collections=("customers", "lines"),
            dialogue_and_tool_events=tel_2hop_events,
            confirmation_required_tools=("refuel_data",),
        )
        self.assertTrue(res_2hop["passed"], res_2hop["receipt"])


class TestCoPlayAndBatchSelection(unittest.TestCase):
    def test_trajectory_doctor_separates_env_fault_recovery_and_redundancy(self) -> None:
        diag_env = diagnose_trajectory(
            status="error",
            error_message="HTTP 503 Service Unavailable from upstream gateway",
            events=[{"tool": "read", "path": "task.md", "exit_code": 0}],
        )
        self.assertTrue(diag_env.is_env_fault)

        diag_heal = diagnose_trajectory(
            status="completed",
            events=[
                {
                    "tool": "bash",
                    "args": "convert --bad-flag a.xlsx",
                    "exit_code": 2,
                    "stderr": "unknown option --bad-flag",
                },
                {"tool": "bash", "args": "convert --input a.xlsx", "exit_code": 0},
            ],
        )
        self.assertFalse(diag_heal.is_env_fault)
        self.assertEqual(len(diag_heal.recovered_errors), 1)
        self.assertEqual(diag_heal.waste_burden, 0)

        diag_bloated = diagnose_trajectory(
            status="completed",
            events=[
                {"tool": "click", "state_hash": "S1"},
                {"tool": "click", "state_hash": "S1"},
                {"tool": "click", "state_hash": "S2"},
                {"tool": "click", "state_hash": "S1"},
            ],
        )
        self.assertEqual(diag_bloated.zero_progress_steps, 1)
        self.assertEqual(diag_bloated.state_oscillations, 1)
        self.assertGreater(diag_bloated.waste_burden, 0)

    def test_train_attribution_filter_and_false_kill_lessons_persistence(self) -> None:
        eval_item = CoPlayCandidateEval(
            task_id="t1",
            official_pass=1,
            hard_check_results={"c_step": 1, "c_bad": 0},
            hard_receipts={"c_bad": "over-strict formatting"},
            mechanism_check_results={"m_formula": 1},
        )
        attr_t1 = filter_train_attribution(eval_item)
        self.assertTrue(attr_t1["official_passed"])
        self.assertEqual(attr_t1["active_failed_receipts"], {})
        self.assertEqual(attr_t1["false_kill_checks"], ["c_bad"])

        with tempfile.TemporaryDirectory() as tmp:
            lessons_file = Path(tmp) / "false_kill_lessons.jsonl"
            cal = OnlineMetaCalibrator(lessons_log_path=lessons_file)
            cal.observe(
                "booking_07",
                official_pass=1,
                hard_results={"c_policy_confirm": 1, "c_strict_turn_cap_5": 0},
                receipts={"c_strict_turn_cap_5": "took 8 turns instead of <=5"},
                paradigm_ids=("interactive_policy_dual_control",),
            )
            self.assertFalse(lessons_file.exists())
            self.assertEqual(cal.export_lessons_jsonl(), 1)
            self.assertTrue(lessons_file.is_file())
            guidance = render_paradigm_guidance_for_compiler(
                "Airline customer wants to rebook flight reservation after confirmation",
                ["db.json"],
                false_kill_lessons_path=lessons_file,
            )
            self.assertIn("c_strict_turn_cap_5", guidance)

    def test_banking_knowledge_wrapped_collections_and_inserted_fk_rows(self) -> None:
        before_db = {
            "users": {
                "data": {
                    "76ad9cc60e": {"user_id": "76ad9cc60e", "email": "wei@example.com"},
                    "9999other": {"user_id": "9999other", "email": "other@example.com"},
                },
                "notes": "Customer profiles",
            },
            "verification_history": {
                "data": {"old_log_1": {"user_id": "9999other", "time_verified": "2025-11-10"}},
                "notes": "Verification audit records",
            },
        }
        after_ok = {
            "users": before_db["users"],
            "verification_history": {
                "data": {
                    "old_log_1": {"user_id": "9999other", "time_verified": "2025-11-10"},
                    "76ad9cc60e_20251114_034000_EST": {
                        "user_id": "76ad9cc60e",
                        "time_verified": "2025-11-14 03:40:00 EST",
                    },
                },
                "notes": "Verification audit records",
            },
        }
        evs = [
            {"role": "user", "content": "My email is wei@example.com"},
            {"role": "assistant", "tool_name": "log_verification", "content": ""},
            {"role": "tool", "content": "Verification logged for ID: 76ad9cc60e"},
        ]
        res_ok = json_state_diff_and_confirmation_guard(
            before_db,
            after_ok,
            target_collections=("users", "verification_history"),
            dialogue_and_tool_events=evs,
            require_target_change=False,
        )
        self.assertTrue(res_ok["passed"], res_ok["receipt"])

        after_bad_collateral = {
            "users": before_db["users"],
            "verification_history": {
                "data": {
                    "old_log_1": {"user_id": "9999other", "time_verified": "TAMPERED"},
                },
                "notes": "Verification audit records",
            },
        }
        res_bad = json_state_diff_and_confirmation_guard(
            before_db,
            after_bad_collateral,
            target_collections=("users", "verification_history"),
            dialogue_and_tool_events=evs,
            require_target_change=False,
        )
        self.assertFalse(res_bad["zero_collateral_passed"])
        self.assertFalse(res_bad["passed"])

    def test_calibrator_idempotent_reload_and_tool_excerpt_cap(self) -> None:
        from corsi.orchestration.operator.diagnose.hybrid_coplay_diagnose import _format_single_event

        with tempfile.TemporaryDirectory() as tmpd:
            log_file = Path(tmpd) / "false_kill_lessons.jsonl"
            cal1 = OnlineMetaCalibrator(lessons_log_path=log_file)
            r1 = cal1.observe(
                "t1", official_pass=1, hard_results={"chk_strict": 0}, receipts={"chk_strict": "too strict"}
            )
            self.assertEqual(r1["newly_quarantined"], ["chk_strict"])
            self.assertFalse(log_file.exists())
            self.assertEqual(cal1.export_lessons_jsonl(), 1)

            cal2 = OnlineMetaCalibrator(lessons_log_path=log_file)
            r2 = cal2.observe(
                "t1", official_pass=1, hard_results={"chk_strict": 0}, receipts={"chk_strict": "too strict"}
            )
            self.assertEqual(r2["newly_quarantined"], ["chk_strict"])
            self.assertEqual(cal2.export_lessons_jsonl(), 1)
            lines = [ln for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1)

        with tempfile.TemporaryDirectory() as ws_tmp:
            before_dir = Path(ws_tmp) / "before"
            after_dir = Path(ws_tmp) / "after"
            before_dir.mkdir()
            after_dir.mkdir()
            (before_dir / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
            (after_dir / ".gitignore").write_text("*.pyc\n.venv/\n", encoding="utf-8")
            (before_dir / "data.csv").write_text("id\n1\n", encoding="utf-8")
            (after_dir / "data.csv").write_text("id\n1\n", encoding="utf-8")
            ok_dot, msg_dot = workspace_collateral_guard(
                before_dir,
                after_dir,
                allowed_modified_rel_paths=("./.gitignore",),
            )
            self.assertTrue(ok_dot, msg_dot)

        ok_env, msg_env = workspace_collateral_guard(
            {".env": "sha_dot_before", "env": "sha_plain_before"},
            {".env": "sha_dot_after", "env": "TAMPERED_PLAIN"},
            allowed_modified_rel_paths=(".env",),
        )
        self.assertFalse(ok_env)
        self.assertIn("protected input modified: env", msg_env)

        long_kb = "KB_DOC: " + ("x" * 1000)
        formatted_tool = _format_single_event({"role": "tool", "content": long_kb})
        self.assertEqual(len(formatted_tool["content"]), len(long_kb))
        formatted_user = _format_single_event({"role": "user", "content": long_kb})
        self.assertEqual(len(formatted_user["content"]), 450)

        single_long = "PLAIN_OUTPUT: " + ("y" * 1600)
        self.assertEqual(_format_single_event({"role": "tool", "content": single_long})["content"], single_long[:1200])

        multi_sec = (
            "## Section Alpha Terms\nClause A1: base rate 2.0% and waiver rule.\n" + ("a" * 900) + "\n"
            "## Section Beta Eligibility\nClause B1: minimum deposit 500.\n" + ("b" * 500) + "\n"
            "### Section Gamma Exceptions\nClause C1: international fee waiver.\n"
        )
        summarized = _format_single_event({"role": "tool", "content": multi_sec})["content"]
        self.assertLessEqual(len(summarized), 1200)
        idx_part, sep, body_part = summarized.partition("\n---\n")
        self.assertEqual(sep, "\n---\n")
        self.assertLessEqual(len(idx_part) + len(sep), 520)
        self.assertGreaterEqual(len(body_part), 680)
        self.assertIn("## Section Alpha Terms", idx_part)
        self.assertIn("## Section Beta Eligibility", idx_part)
        self.assertIn("### Section Gamma Exceptions", idx_part)
        self.assertIn("Clause A1: base rate 2.0% and waiver rule.", body_part)

        multi_hits = "\n".join(
            f"{i}. Hit {i} Overview Title\n" + "\n".join(f"## Sub {i}.{j} Details\n" + ("z" * 120) for j in range(1, 5))
            for i in range(1, 7)
        )
        hit_sum = _format_single_event({"role": "tool", "content": multi_hits})["content"]
        hit_idx, hit_sep, _ = hit_sum.partition("\n---\n")
        self.assertEqual(hit_sep, "\n---\n")
        self.assertLessEqual(len(hit_sum), 1200)
        self.assertIn("1. Hit 1 Overview Title", hit_idx)
        self.assertIn("6. Hit 6 Overview Title", hit_idx)
        self.assertNotIn("## Sub 1.1 Details", hit_idx)


if __name__ == "__main__":
    unittest.main()
