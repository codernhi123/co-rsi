# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for Wallace RSI digester assembly, SQLite TaskDatabase, and DigesterSwarm."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest

from corsi.algorithm.wallace.digester import (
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
            failed_tests=() if passed else ("tests/test_mod.py::test_zero",),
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

    # Cut the leading filler block of Judge's test log and mark trailing filler no_signal.
    log_nums = [
        line.split("│", 1)[0].strip() for line in record.text.splitlines() if "│ verbose noise line number" in line
    ]
    cut_span = f"{log_nums[-78]}-{log_nums[-40]}"
    no_sig_span = f"{log_nums[-39]}-{log_nums[-1]}"
    reply = parse_reply(
        json.dumps(
            {
                "cuts": [{"lines": cut_span, "what": "verbose pytest noise"}],
                "no_signal": [{"lines": no_sig_span, "what": "trailing output"}],
                "actions": {"S003": "run mod unit test"},
            }
        )
    )
    digest = build_digest(record, reply)
    assert "⟦Episode outcome⟧" in digest
    assert "⟦Agent's system prompt⟧" in digest
    assert "⟦Agent's action · S003–S004 · bash: run mod unit test · ×2⟧" in digest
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
                        "reason": "blank_root_gate_net_passes_below_threshold",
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
            assert "dead: passes too few tasks more than its parent" in rows_text

            # Read-only enforcement rejects writes and ATTACH.
            write_err = await db.query("DELETE FROM Nodes;")
            assert "SQLite error occurred:" in write_err
            attach_err = await db.query("ATTACH DATABASE ':memory:' AS other;")
            assert "SQLite error occurred:" in attach_err

            overview = await db.overview("root", ["t1"])
            assert "2 nodes made 2 changes to harness items in all" in overview
            assert "1 of passed episodes of 1 node" in overview
            assert "The parent's own passed episodes of it: 1 digest in the database" in overview

            hist = await db.surface_history(("prompt_section", "skill", "tool", "rail"), last_nodes=2)
            assert "The tree has 2 nodes besides the seed. By surface:" in hist
            assert "skill: 1 item change; last changed by node n1" in hist
            assert "tool: 0 item changes" in hist or "tool: no changes" in hist or "tool: never changed" in hist
            assert await db.passed_episodes("root") == {"t1": ["ep1"]}

            # Strict read-only mode works concurrently without touching the DB schema.
            ro_db = TaskDatabase(tmp_path, read_only=True)
            try:
                ro_rows = await ro_db.query("SELECT nodeID FROM Nodes ORDER BY placed;")
                assert "root" in ro_rows and "n1" in ro_rows
                assert await ro_db.get("root", "t1") == "failed digest"
                assert "SQLite error occurred:" in await ro_db.query("DELETE FROM Nodes;")
            finally:
                ro_db.close()

            # Monotonic sync preserves existing rows on partial incremental sync (no DELETE wipe).
            await db.sync_from_payload(
                {
                    "nodes": [
                        {
                            "node_id": "n3",
                            "derived_from": "n1",
                            "dead": False,
                            "reason": "",
                            "hypothesis": "H3",
                            "explanation": "E3",
                            "placed": 3,
                            "edits": [],
                            "own_counts": {"t1": {"passes": 4, "episodes": 4}},
                        }
                    ]
                }
            )
            all_nodes = await db.query("SELECT nodeID FROM Nodes ORDER BY placed;")
            assert "root" in all_nodes and "n1" in all_nodes and "n2" in all_nodes and "n3" in all_nodes
        finally:
            db.close()

    asyncio.run(_run())


def test_clip_text_reports_exact_omission_count() -> None:
    from corsi.algorithm.wallace.digester.database import clip_text

    text = "0123456789" * 20  # 200 chars
    clipped = clip_text(text, 60)
    assert len(clipped) <= 60
    assert "characters cut]..." in clipped
    head, rest = clipped.split("\n...[", 1)
    _, tail = rest.split("]...\n", 1)
    expected_omitted = len(text) - len(head) - len(tail)
    assert f"[{expected_omitted} characters cut]" in clipped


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


def test_digester_sends_unclipped_input_does_not_poison_db_on_error_and_sanitizes_logs(tmp_path: Path, caplog) -> None:
    seen_prompt_lengths: list[int] = []

    async def flaky_chat(messages: list[dict[str, str]]) -> str:
        user_content = messages[1]["content"]
        seen_prompt_lengths.append(len(user_content))
        if "t_bad" in user_content:
            raise RuntimeError("Error code: 500 - transient backend error")
        if "Respond with ONE JSON object" in messages[0]["content"]:
            return json.dumps({"cuts": [], "actions": {}})
        # Deliberately omit step marker S001 and invent S999 to trigger check_digest_summary warning.
        return "Summary citing nonexistent S999."

    async def _run() -> None:
        db = TaskDatabase(tmp_path)
        try:
            swarm = DigesterSwarm(
                chat=flaky_chat,
                db_conn=db,
                log_dir=tmp_path / "logs",
                summary_chars=300,
            )
            huge_ok = CleanedRun(
                outcome=RunOutcome(
                    task_id="org/repo:t_ok", resolved=False, score=0.0, reason="fail", result_type="answer"
                ),
                source="corsi_evaluation",
                system_prompt="sys",
                steps=(
                    Step(step_id="S001", role="tool", tool="bash", command="cat log.txt", text="A" * 5000, status="ok"),
                ),
                test_log=None,
            )
            bad_ep = CleanedRun(
                outcome=RunOutcome(task_id="t_bad", resolved=False, score=0.0, reason="boom", result_type="answer"),
                source="corsi_evaluation",
                system_prompt="sys",
                steps=(Step(step_id="S001", role="tool", tool="bash", command="pytest", text="B" * 200, status="ok"),),
                test_log=None,
            )
            with caplog.at_level(logging.WARNING):
                digests = await swarm.digest_episodes(
                    node_id="node/1:a",
                    failed_runs={"org/repo:t_ok": huge_ok, "t_bad": bad_ep},
                )
            # Full unclipped input is sent to the digester model (no silent 160k truncation).
            assert max(seen_prompt_lengths) >= 5000
            # Healthy episode is persisted; failed episode is NOT written as a corrupted fallback to proposer.db.
            assert "org/repo:t_ok" in digests
            assert "t_bad" not in digests
            assert await db.get("node/1:a", "org/repo:t_ok") is not None
            assert await db.get("node/1:a", "t_bad") is None
            # check_digest_summary logs warning on invented marker S999, and log paths sanitize '/' and ':'.
            assert any("summary check" in rec.message for rec in caplog.records)
            assert any("cut failed" in rec.message for rec in caplog.records)
            assert list((tmp_path / "logs").glob("node_1_a/org_repo_t_ok/*.json"))
        finally:
            db.close()

    asyncio.run(_run())


def test_digester_swarm_skips_cut_llm_call_when_no_cuttable_lines_or_tool_steps(tmp_path: Path) -> None:
    calls: list[str] = []

    async def tracking_chat(messages: list[dict[str, str]]) -> str:
        if "Respond with ONE JSON object" in messages[0]["content"]:
            calls.append("cut")
            return json.dumps({"cuts": [], "actions": {}})
        calls.append("summary")
        return "⟦Task⟧ Question answered.\n⟦Judge⟧ Failed with wrong value."

    async def _run() -> None:
        db = TaskDatabase(tmp_path)
        try:
            swarm = DigesterSwarm(chat=tracking_chat, db_conn=db, log_dir=tmp_path / "logs", summary_chars=400)
            short_single_turn = CleanedRun(
                outcome=RunOutcome(
                    task_id="t_short", resolved=False, score=0.0, reason="", result_type="answer", output="5"
                ),
                source="corsi_evaluation",
                system_prompt="Be concise.",
                steps=(
                    Step(step_id="S001", role="user", text="What is 2+2?"),
                    Step(step_id="S002", role="assistant", text="5"),
                ),
                test_log=None,
            )
            long_single_turn = CleanedRun(
                outcome=RunOutcome(
                    task_id="t_long", resolved=False, score=0.0, reason="", result_type="answer", output="5"
                ),
                source="corsi_evaluation",
                system_prompt="Be concise.",
                steps=(
                    Step(step_id="S001", role="user", text="Context: " + ("word " * 200)),
                    Step(step_id="S002", role="assistant", text="5"),
                ),
                test_log=None,
            )
            digests = await swarm.digest_episodes(
                node_id="n1",
                failed_runs={"t_short": short_single_turn, "t_long": long_single_turn},
            )
            assert "⟦Task · S001⟧\nWhat is 2+2?" in digests["t_short"]
            assert "⟦Agent's reply · S002⟧\n5" in digests["t_short"]
            # Zero cut LLM calls for both single-turn episodes; only long episode triggers summary LLM call.
            assert calls == ["summary"]
            assert await db.get_summary("n1", "t_long") == "⟦Task⟧ Question answered.\n⟦Judge⟧ Failed with wrong value."
        finally:
            db.close()

    asyncio.run(_run())


def test_digester_isolates_db_put_error_and_caches_passed_nodes(tmp_path: Path, caplog):
    async def chat_with_fail(messages: list[dict[str, str]]) -> str:
        if "t_err" in messages[1]["content"]:
            raise RuntimeError("provider 500")
        if "Respond with ONE JSON object" in messages[0]["content"]:
            return json.dumps({"cuts": [], "actions": {}})
        return "Summary ok citing S001."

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
                steps=(
                    Step(step_id="S001", role="tool", tool="bash", command="pytest", text="failed", status="failed"),
                ),
                test_log=None,
            )
            run_db_bad = CleanedRun(
                outcome=RunOutcome(task_id="t_db_bad", resolved=False, score=0.0, reason="f", result_type="answer"),
                source="corsi_evaluation",
                system_prompt="sys",
                steps=(
                    Step(step_id="S001", role="tool", tool="bash", command="pytest", text="failed", status="failed"),
                ),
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
            assert "t_err" not in out
            assert "t_db_bad" not in out
            assert any("cut failed" in rec.message for rec in caplog.records)
            assert any("db put failed" in rec.message for rec in caplog.records)
            assert await db.has_any_digest("n1", "t_pass_only") is True
            assert await db.has_any_digest("n1", "t_missing") is False
        finally:
            db.close()

    asyncio.run(_run())


def test_task_database_cross_process_wal_live_visibility(tmp_path: Path) -> None:
    import subprocess
    import sys

    writer_db = TaskDatabase(tmp_path, read_only=False)
    reader_db = TaskDatabase(tmp_path, read_only=True)
    try:
        script = (
            "import asyncio; "
            "from pathlib import Path; "
            "from corsi.algorithm.wallace.digester.database import TaskDatabase; "
            f"db = TaskDatabase(Path({str(tmp_path)!r}), read_only=False); "
            "asyncio.run(db.put('attempt-00000009', 'task_wal', 'live cross-process digest', digest_summary='wal summary')); "
            "db.close()"
        )
        proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
        assert asyncio.run(reader_db.get("attempt-00000009", "task_wal")) == "live cross-process digest"
        queried = asyncio.run(
            reader_db.query("SELECT digest_summary FROM FailedEpisodeDigests WHERE nodeID = 'attempt-00000009';")
        )
        assert "wal summary" in queried
    finally:
        reader_db.close()
        writer_db.close()


def test_task_database_update_summary_expected_digest_guard_and_atomic_logs(tmp_path: Path) -> None:
    async def _run() -> None:
        db = TaskDatabase(tmp_path)
        try:
            await db.put("n1", "t1", "digest-v1", digest_summary="summary-v1", digest_type="failed")
            await db.put(
                "n1",
                "t1",
                "passed-v1",
                digest_summary="passed-summary-v1",
                digest_type="passed",
                episode_id="ep1",
            )

            # Stale expected_digest must NOT overwrite the existing summary.
            await db.update_summary("n1", "t1", "stale-summary", expected_digest="digest-v0")
            assert await db.get_summary("n1", "t1") == "summary-v1"
            await db.update_summary(
                "n1", "t1", "stale-passed-summary", episode_id="ep1", expected_digest="passed-v0"
            )
            assert "passed-summary-v1" in await db.query(
                "SELECT digest_summary FROM PassedEpisodeDigests WHERE nodeID='n1' AND taskID='t1' AND episodeID='ep1';"
            )

            # Matching expected_digest updates cleanly.
            await db.update_summary("n1", "t1", "summary-v2", expected_digest="digest-v1")
            assert await db.get_summary("n1", "t1") == "summary-v2"
            await db.update_summary(
                "n1", "t1", "passed-summary-v2", episode_id="ep1", expected_digest="passed-v1"
            )
            assert "passed-summary-v2" in await db.query(
                "SELECT digest_summary FROM PassedEpisodeDigests WHERE nodeID='n1' AND taskID='t1' AND episodeID='ep1';"
            )
        finally:
            db.close()

    asyncio.run(_run())

    log_dir = tmp_path / "atomic_logs"
    DigesterSwarm._write_log_text(log_dir, "digest.txt", "hello atomic")
    DigesterSwarm._write_log_json(log_dir, "meta.json", {"ok": True})
    assert (log_dir / "digest.txt").read_text(encoding="utf-8") == "hello atomic"
    assert json.loads((log_dir / "meta.json").read_text(encoding="utf-8")) == {"ok": True}
    # No leftover temporary files remain after atomic replace.
    assert sorted(p.name for p in log_dir.iterdir()) == ["digest.txt", "meta.json"]


def test_task_database_concurrent_wal_writers_and_readers(tmp_path: Path) -> None:
    import concurrent.futures

    async def _run() -> None:
        writer = TaskDatabase(tmp_path, read_only=False)
        readers = [TaskDatabase(tmp_path, read_only=True) for _ in range(3)]
        try:
            # Seed root node so foreign keys / tables are populated before concurrent bursts.
            await writer.sync_from_payload(
                {
                    "nodes": [
                        {
                            "node_id": "seed",
                            "derived_from": None,
                            "dead": False,
                            "reason": "",
                            "hypothesis": "",
                            "explanation": "",
                            "placed": 0,
                            "edits": [],
                            "own_counts": {},
                        }
                    ]
                }
            )

            async def write_batch(idx: int) -> None:
                nid = f"n{idx}"
                await writer.sync_from_payload(
                    {
                        "nodes": [
                            {
                                "node_id": nid,
                                "derived_from": "seed",
                                "dead": False,
                                "reason": "",
                                "hypothesis": f"h{idx}",
                                "explanation": f"e{idx}",
                                "placed": idx + 1,
                                "edits": [],
                                "own_counts": {"t1": {"passes": 1, "episodes": 2}},
                            }
                        ]
                    }
                )
                digest_text = f"digest-{idx}"
                await writer.put(nid, "t1", digest_text, digest_summary=f"s0-{idx}", digest_type="failed")
                await writer.update_summary(nid, "t1", f"s1-{idx}", expected_digest=digest_text)

            def read_loop(reader: TaskDatabase) -> list[str]:
                outputs: list[str] = []
                for _ in range(8):
                    outputs.append(reader._sql_execute("SELECT COUNT(*) FROM Nodes;"))
                    outputs.append(reader._sql_execute("SELECT COUNT(*) FROM FailedEpisodeDigests;"))
                return outputs

            loop = asyncio.get_running_loop()
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                reader_futures = [loop.run_in_executor(pool, read_loop, r) for r in readers]
                await asyncio.gather(*(write_batch(i) for i in range(12)))
                read_results = await asyncio.gather(*reader_futures)

            for outputs in read_results:
                for text in outputs:
                    assert "SQLite error occurred:" not in text

            assert "13" in await readers[0].query("SELECT COUNT(*) FROM Nodes;")
            assert "12" in await readers[0].query("SELECT COUNT(*) FROM FailedEpisodeDigests;")
            for idx in range(12):
                assert await readers[0].get_summary(f"n{idx}", "t1") == f"s1-{idx}"
        finally:
            for r in readers:
                r.close()
            writer.close()

    asyncio.run(_run())


def test_digester_propagates_budget_exhausted_without_swallowing(tmp_path: Path) -> None:
    from corsi.algorithm.wallace.operators.diagnose.wallace_digester import WallaceDigester
    from corsi.contracts.models import DiagnoseInput, OperatorContext, ScopeView
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    async def _budget_chat(_messages: list[dict[str, str]]) -> str:
        raise BudgetExhausted("Observed run budget exhausted")

    async def _run_swarm() -> None:
        db = TaskDatabase(tmp_path / "swarm_db")
        try:
            swarm = DigesterSwarm(chat=_budget_chat, db_conn=db, summary_chars=200)
            run = CleanedRun(
                outcome=RunOutcome(task_id="t1", resolved=False, score=0.0, reason="fail", result_type="answer"),
                source="corsi_evaluation",
                system_prompt="",
                steps=(Step(step_id="S001", role="tool", tool="bash", command="ls", text="err", status="failed"),),
                test_log=None,
            )
            with pytest.raises(BudgetExhausted):
                await swarm.digest_one("n1", "t1", run)
            with pytest.raises(BudgetExhausted):
                await swarm.digest_episodes(node_id="n1", failed_runs={"t1": run})
        finally:
            db.close()

    asyncio.run(_run_swarm())

    class _BudgetModel:
        async def invoke(self, **_kw):
            raise BudgetExhausted("Observed run budget exhausted")

    digester = WallaceDigester()
    item = {
        "task_id": "t1",
        "status": "graded",
        "scores": {"correct": 0.0},
        "calls": [
            {
                "stage": "execute",
                "result": {
                    "output": {
                        "answer": "wrong",
                        "trace": [
                            {
                                "type": "message",
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [{"id": "c1", "function": {"name": "bash", "arguments": "{}"}}],
                                },
                            },
                            {"type": "message", "message": {"role": "tool", "tool_call_id": "c1", "content": "err"}},
                        ],
                    },
                },
            }
        ],
    }
    ctx = OperatorContext(
        call_id="d1",
        config={"component_state_dir": str(tmp_path / "diag_state")},
        llm=_BudgetModel(),
    )
    req = DiagnoseInput(
        parent=ScopeView("s0", {}),
        rollout={"snapshot_id": "s0"},
        stage_notes={"wallace_digest_batch": [{"node_id": "n1", "task_id": "t1", "passed_episode": "", "item": item}]},
    )
    with pytest.raises(BudgetExhausted):
        digester.run(req, ctx)


def test_digester_summary_failure_does_not_poison_db_and_retries_cleanly(tmp_path: Path) -> None:
    calls = 0

    async def _flaky_chat(_messages: list[dict[str, str]]) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient summary failure")
        return "⟦Episode outcome⟧ Recovered summary citing S001."

    async def _run() -> None:
        db = TaskDatabase(tmp_path)
        try:
            swarm = DigesterSwarm(chat=_flaky_chat, db_conn=db, summary_chars=200)
            run = CleanedRun(
                outcome=RunOutcome(
                    task_id="t1", resolved=False, score=0.0, reason="fail", result_type="answer", output="x" * 400
                ),
                source="corsi_evaluation",
                system_prompt="",
                steps=(Step(step_id="S001", role="assistant", text="y" * 400),),
                test_log=None,
            )
            with pytest.raises(RuntimeError, match="transient summary failure"):
                await swarm.digest_one("n1", "t1", run)
            assert await db.get("n1", "t1") is None
            assert await db.get_summary("n1", "t1") is None
            assert calls == 1

            await swarm.digest_one("n1", "t1", run)
            assert calls == 2
            assert await db.get_summary("n1", "t1") == "⟦Episode outcome⟧ Recovered summary citing S001."
        finally:
            db.close()

    asyncio.run(_run())


def test_task_database_memory_and_readonly_dir(tmp_path: Path) -> None:
    import os
    import sqlite3
    import stat

    # 1. In-memory DB supports sync, load_digests, set_read_only(), SQL queries, and rejects writes after lock.
    mem = TaskDatabase(":memory:")
    try:
        asyncio.run(
            mem.sync_from_payload(
                {
                    "nodes": [
                        {
                            "node_id": "seed",
                            "derived_from": None,
                            "dead": False,
                            "placed": 0,
                            "own_counts": {"t1": {"passes": 0, "episodes": 2}},
                        }
                    ]
                }
            )
        )
        mem.load_digests(
            [
                {
                    "node_id": "seed",
                    "task_id": "t1",
                    "passed_episode": "",
                    "digest": "full failed digest",
                    "digest_summary": "short failed summary",
                }
            ]
        )
        mem.set_read_only()
        assert "seed" in asyncio.run(mem.query("SELECT nodeID FROM Nodes;"))
        assert "full failed digest" in asyncio.run(mem.query("SELECT digest FROM FailedEpisodeDigests;"))
        with pytest.raises(sqlite3.OperationalError):
            asyncio.run(mem.put("seed", "t2", "d", digest_summary="s"))
    finally:
        mem.close()

    # 2. File-backed read_only=True opens cleanly on a chmod 0550 directory (M1).
    if os.name == "posix" and os.geteuid() != 0:
        ro_dir = tmp_path / "ro_db"
        writer = TaskDatabase(ro_dir, read_only=False)
        asyncio.run(writer.put("seed", "t1", "ro digest", digest_summary="ro summary"))
        writer.close()
        ro_dir.chmod(stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP)
        try:
            reader = TaskDatabase(ro_dir, read_only=True)
            try:
                assert asyncio.run(reader.get("seed", "t1")) == "ro digest"
                assert "ro digest" in asyncio.run(reader.query("SELECT digest FROM FailedEpisodeDigests;"))
            finally:
                reader.close()
        finally:
            ro_dir.chmod(0o755)

        # 3. Legacy WAL-mode DB in a read-only directory falls back to immutable=1 during query execution.
        wal_dir = tmp_path / "wal_ro_db"
        wal_dir.mkdir()
        wal_file = wal_dir / "proposer.db"
        wal_conn = sqlite3.connect(str(wal_file))
        try:
            wal_conn.execute("PRAGMA journal_mode = WAL;")
            wal_conn.execute("CREATE TABLE Nodes (nodeID TEXT PRIMARY KEY);")
            wal_conn.execute("INSERT INTO Nodes (nodeID) VALUES ('wal-seed');")
            wal_conn.commit()
            wal_conn.execute("PRAGMA wal_checkpoint(FULL);")
        finally:
            wal_conn.close()
        # Ensure WAL journal header remains and directory cannot create -shm/-wal files.
        wal_dir.chmod(stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP)
        try:
            wal_reader = TaskDatabase(wal_dir, read_only=True)
            try:
                out = asyncio.run(wal_reader.query("SELECT nodeID FROM Nodes;"))
                assert "wal-seed" in out
                assert "SQLite error occurred:" not in out
            finally:
                wal_reader.close()
        finally:
            wal_dir.chmod(0o755)


def test_wallace_digester_rejects_legacy_batch_file() -> None:
    from types import SimpleNamespace

    from corsi.algorithm.wallace.operators.diagnose.wallace_digester import WallaceDigester
    from corsi.contracts.models import DiagnoseInput, OperatorContext

    digester = WallaceDigester()
    ctx = OperatorContext(call_id="d1", config={})
    req = DiagnoseInput(
        parent=SimpleNamespace(snapshot_id="s1", files={}),
        rollout={"items": []},
        stage_notes={"wallace_batch_file": "/tmp/legacy.json"},
    )
    with pytest.raises(ValueError, match="wallace_batch_file is no longer supported"):
        digester.run(req, ctx)
