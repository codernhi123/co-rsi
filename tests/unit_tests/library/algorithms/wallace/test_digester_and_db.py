# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for Wallace RSI digester assembly, SQLite TaskDatabase, and DigesterSwarm."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest

from library.algorithms.wallace.digester import (
    CleanedLog,
    CleanedRun,
    DigesterSwarm,
    RunOutcome,
    Step,
    TaskDatabase,
    build_digest,
    check_digest_summary,
    number_record,
    parse_reply,
)

pytestmark = pytest.mark.unit


def _sample_run(*, passed: bool = False, long_output: bool = True) -> CleanedRun:
    filler = "\n".join(f"verbose noise line number {idx} with extra padding text here" for idx in range(1, 40))
    tb = (
        "Traceback (most recent call last):\n"
        '  File "pkg/mod.py", line 12, in solve\n'
        "    return 1 / 0\n"
        "ZeroDivisionError: division by zero"
    )
    tool_out = f"{filler}\n{tb}\n{filler}" if long_output else "short ok output"
    return CleanedRun(
        outcome=RunOutcome(
            task_id="t1",
            resolved=passed,
            score=1.0 if passed else 0.0,
            reason="passed" if passed else "1 failed",
            result_type="pass" if passed else "fail",
            failed_fail_to_pass=() if passed else ("tests/test_mod.py::test_zero",),
            failed_pass_to_pass=(),
        ),
        source="test",
        system_prompt="You are a coding agent.",
        steps=(
            Step(step_id="S001", role="user", text="Fix division by zero."),
            Step(step_id="S002", role="assistant", reasoning="Inspect tests first.", text="Running pytest."),
            Step(
                step_id="S003",
                role="tool",
                tool="bash",
                command="pytest tests/test_mod.py",
                status="failed" if not passed else "ok",
                exit_code=1 if not passed else 0,
                text=tool_out,
            ),
            Step(
                step_id="S004",
                role="tool",
                tool="bash",
                command="pytest tests/test_mod.py",
                status="failed" if not passed else "ok",
                exit_code=1 if not passed else 0,
                text=tool_out,
            ),
        ),
        test_log=CleanedLog(
            text=f"{filler}\nFAILED tests/test_mod.py::test_zero\n{filler}" if long_output else "1 passed",
            rules=("pytest",),
            kept_whole=not long_output,
            original_chars=len(filler) * 2 + 40 if long_output else 8,
        ),
        patch="diff --git a/pkg/mod.py b/pkg/mod.py\n+return 0\n",
        harness_use=("Skill used: triage",),
    )


def test_number_record_protects_failures_and_build_digest_cuts_and_folds() -> None:
    run = _sample_run(passed=False, long_output=True)
    record = number_record(run)

    assert record.count > 20
    # Traceback and failing test line stay unnumbered (protected).
    assert "Traceback (most recent call last):" in record.text
    assert "│ Traceback (most recent call last):" not in record.text
    assert "│ ZeroDivisionError: division by zero" not in record.text
    assert "│ FAILED tests/test_mod.py::test_zero" not in record.text

    reply = parse_reply(
        json.dumps(
            {
                "cuts": [{"lines": "L0001-L0030", "what": "verbose pytest noise"}],
                "no_signal": [{"lines": "L0040-L0070", "what": "trailing output"}],
                "actions": {"S003": "run mod unit test"},
            }
        )
    )
    digest = build_digest(record, reply)
    assert "⟦Episode outcome⟧" in digest
    assert "⟦System prompt⟧" in digest
    assert "⟦Agent's action · S003–S004 ×2 · bash: run mod unit test⟧" in digest
    assert "⟦cut:" in digest
    assert "verbose pytest noise" in digest
    assert "⟦no clear signal:" in digest
    assert "ZeroDivisionError: division by zero" in digest
    assert "FAILED tests/test_mod.py::test_zero" in digest
    assert "⟦Agent's patch⟧" in digest


def test_task_database_sync_query_readonly_overview_and_surface_history(tmp_path: Path) -> None:
    async def _run() -> None:
        db = TaskDatabase(tmp_path)
        try:
            payload = {
                "nodes": [
                    {
                        "node_id": "root",
                        "derived_from": None,
                        "dead": False,
                        "reason": "",
                        "hypothesis": None,
                        "explanation": None,
                        "placed": 0,
                        "edits": [],
                        "own_counts": {"t1": {"passes": 1, "episodes": 4}, "t2": {"passes": 2, "episodes": 4}},
                    },
                    {
                        "node_id": "n1",
                        "derived_from": "root",
                        "dead": False,
                        "reason": "",
                        "hypothesis": "Add error triage skill",
                        "explanation": "Added triage skill",
                        "placed": 1,
                        "edits": [
                            {
                                "surface": "skill",
                                "name": "triage",
                                "operation": "add",
                                "path": "",
                                "target_task_ids": ["t1"],
                            }
                        ],
                        "own_counts": {"t1": {"passes": 3, "episodes": 4}},
                    },
                    {
                        "node_id": "n2",
                        "derived_from": "root",
                        "dead": True,
                        "reason": "blank_root_gate_no_gain_against_derived_from_node",
                        "hypothesis": "Tweak prompt",
                        "explanation": "Edited prompt",
                        "placed": 2,
                        "edits": [
                            {
                                "surface": "prompt_section",
                                "name": "rules",
                                "operation": "modify",
                                "path": "",
                                "target_task_ids": ["t1"],
                            }
                        ],
                        "own_counts": {"t1": {"passes": 0, "episodes": 2}},
                    },
                ]
            }
            await db.sync_from_payload(payload)
            await db.put("root", "t1", "failed digest", digest_summary="failed summary", digest_type="failed")
            await db.put(
                "root",
                "t1",
                "passed digest",
                digest_summary="passed summary",
                digest_type="passed",
                episode_id="ep1",
            )

            rows_text = await db.query("SELECT nodeID, status FROM Nodes ORDER BY placed;")
            assert "showing 3 of 3 rows" in rows_text
            assert "dead: no gain over its parent" in rows_text

            # Read-only enforcement rejects writes and ATTACH.
            write_err = await db.query("DELETE FROM Nodes;")
            assert "SQLite error occurred:" in write_err
            attach_err = await db.query("ATTACH DATABASE ':memory:' AS other;")
            assert "SQLite error occurred:" in attach_err

            overview = await db.overview("root", ["t1"])
            assert "3 placed nodes (2 live, 1 dead)" in overview
            assert "parent has 1 passed-episode digest(s)" in overview
            assert "Parent (root) own results on non-focus tasks: 1." in overview

            hist = await db.surface_history(("prompt_section", "skill", "tool", "rail"), recent_nodes=2)
            assert "skill: 1 total, 1 recent (last changed by n1)" in hist
            assert "tool: 0 total, 0 recent (never changed)" in hist
            assert await db.passed_episodes("root") == {"t1": ["ep1"]}
        finally:
            db.close()

    asyncio.run(_run())


def test_digester_swarm_digests_failed_and_capped_passed_and_caches(tmp_path: Path) -> None:
    calls: list[str] = []

    async def fake_chat(messages: list[dict[str, str]]) -> str:
        system = messages[0]["content"]
        if "Respond with ONE JSON object" in system:
            calls.append("cut")
            return json.dumps({"cuts": [{"lines": "L0001-L0015", "what": "noise"}], "actions": {"S003": "test"}})
        calls.append("summary")
        return "Summary citing S003 with `ZeroDivisionError: division by zero`."

    async def _run() -> None:
        db = TaskDatabase(tmp_path)
        try:
            swarm = DigesterSwarm(chat=fake_chat, db_conn=db, log_dir=tmp_path / "logs", summary_chars=400)
            failed_run = _sample_run(passed=False, long_output=True)
            passed_run = _sample_run(passed=True, long_output=False)

            digests = await swarm.digest_episodes(
                node_id="n1",
                failed_runs={"t1": failed_run},
                passed_runs={"t1": [("ep1", passed_run), ("ep2", passed_run), ("ep3", passed_run)]},
            )
            assert "t1" in digests
            # Only up to 2 passed episodes are digested even though 3 were passed.
            assert await db.passed_episodes("n1") == {"t1": ["ep1", "ep2"]}

            stored_summary = await db.get_summary("n1", "t1")
            assert stored_summary is not None
            assert stored_summary.startswith("⟦Harness use⟧ Skill used: triage\n")
            assert len(stored_summary) <= 400

            missing, unknown = check_digest_summary(stored_summary, digests["t1"])
            assert missing == []
            assert unknown == []

            # Second call hits cache with zero new model calls.
            prev_calls = len(calls)
            again = await swarm.digest_episodes(
                node_id="n1",
                failed_runs={"t1": failed_run},
                passed_runs={"t1": [("ep1", passed_run), ("ep2", passed_run)]},
            )
            assert again == digests
            assert len(calls) == prev_calls
        finally:
            db.close()

    asyncio.run(_run())


def test_digester_swarm_clips_oversized_input_and_survives_provider_400(tmp_path: Path) -> None:
    seen_prompt_lengths: list[int] = []

    async def flaky_chat(messages: list[dict[str, str]]) -> str:
        user_content = messages[1]["content"]
        seen_prompt_lengths.append(len(user_content))
        if "t_bad" in user_content:
            raise RuntimeError("Error code: 400 - context_length_exceeded")
        if "Respond with ONE JSON object" in messages[0]["content"]:
            return json.dumps({"cuts": [], "actions": {}})
        return "Compact summary of t_ok."

    async def _run() -> None:
        db = TaskDatabase(tmp_path)
        try:
            swarm = DigesterSwarm(
                chat=flaky_chat,
                db_conn=db,
                log_dir=tmp_path / "logs",
                summary_chars=300,
                max_input_chars=600,
            )
            huge_ok = CleanedRun(
                outcome=RunOutcome(task_id="t_ok", resolved=False, score=0.0, reason="fail", result_type="answer"),
                source="corsi_evaluation",
                system_prompt="sys",
                steps=(Step(step_id="S001", role="assistant", text="A" * 5000),),
                test_log=None,
            )
            bad_ep = CleanedRun(
                outcome=RunOutcome(task_id="t_bad", resolved=False, score=0.0, reason="boom", result_type="answer"),
                source="corsi_evaluation",
                system_prompt="sys",
                steps=(Step(step_id="S001", role="assistant", text="B" * 200),),
                test_log=None,
            )
            digests = await swarm.digest_episodes(node_id="n1", failed_runs={"t_ok": huge_ok, "t_bad": bad_ep})
            assert "t_ok" in digests and "t_bad" in digests
            assert max(seen_prompt_lengths) < 1200
            assert await db.get("n1", "t_bad") is not None
        finally:
            db.close()

    asyncio.run(_run())


def test_digester_logs_warning_isolates_db_put_error_and_caches_passed_nodes(tmp_path: Path, caplog):
    async def chat_with_fail(messages: list[dict[str, str]]) -> str:
        if "t_err" in messages[1]["content"]:
            raise RuntimeError("provider 500")
        if "Respond with ONE JSON object" in messages[0]["content"]:
            return json.dumps({"cuts": [], "actions": {}})
        return "Summary ok."

    async def _run() -> None:
        db = TaskDatabase(tmp_path)
        try:
            orig_put = db.put

            async def flaky_put(node_id, task_id, *args, **kwargs):
                if task_id == "t_db_bad":
                    raise OSError("disk busy")
                return await orig_put(node_id, task_id, *args, **kwargs)

            db.put = flaky_put  # type: ignore[method-assign]
            swarm = DigesterSwarm(chat=chat_with_fail, db_conn=db, log_dir=tmp_path / "logs", summary_chars=400)
            run_err = CleanedRun(
                outcome=RunOutcome(task_id="t_err", resolved=False, score=0.0, reason="f", result_type="answer"),
                source="corsi_evaluation",
                system_prompt="sys",
                steps=(Step(step_id="S001", role="assistant", text="step"),),
                test_log=None,
            )
            run_db_bad = CleanedRun(
                outcome=RunOutcome(task_id="t_db_bad", resolved=False, score=0.0, reason="f", result_type="answer"),
                source="corsi_evaluation",
                system_prompt="sys",
                steps=(Step(step_id="S001", role="assistant", text="step"),),
                test_log=None,
            )
            run_pass = CleanedRun(
                outcome=RunOutcome(task_id="t_pass_only", resolved=True, score=1.0, reason="ok", result_type="answer"),
                source="corsi_evaluation",
                system_prompt="sys",
                steps=(Step(step_id="S001", role="assistant", text="ok"),),
                test_log=None,
            )
            with caplog.at_level(logging.WARNING):
                out = await swarm.digest_episodes(
                    node_id="n1",
                    failed_runs={"t_err": run_err, "t_db_bad": run_db_bad},
                    passed_runs={"t_pass_only": [("ep1", run_pass)]},
                )
            assert "t_err" in out and "t_db_bad" in out
            assert any("cut failed" in rec.message for rec in caplog.records)
            assert any("db put failed" in rec.message for rec in caplog.records)
            assert await db.has_any_digest("n1", "t_pass_only") is True
            assert await db.has_any_digest("n1", "t_missing") is False
        finally:
            db.close()

    asyncio.run(_run())
