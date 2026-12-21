from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from corsi.substrate.preparation import PreparationContext
from examples.jev_model_rsi.src.bfcl_v3_benchmark import (
    BfclV3MultiTurnBenchmark,
    prepare_bfcl_v3_multi_turn,
)


def test_bfcl_v3_mock_prepare_and_score_answer(tmp_path: Path) -> None:
    ds_dir = tmp_path / "bfcl_ds"
    manifest_path = prepare_bfcl_v3_multi_turn(
        ds_dir,
        cache_root=tmp_path / "cache",
        counts={"train": 1, "val": 1, "test": 1},
        mock=True,
    )
    assert manifest_path.is_file()

    norm = BfclV3MultiTurnBenchmark.resolve_config({"manifest": str(manifest_path)}, base_dir=tmp_path)
    ctx = PreparationContext(tmp_path / "runtime", "run-id", "prepare-id", None)
    prepared = BfclV3MultiTurnBenchmark.prepare(norm, ctx)
    assert len(prepared["tasks"]) == 3
    for task in prepared["tasks"]:
        assert Path(task["public_input"]["corpus_dir"]).is_dir()

    train_row = json.loads((ds_dir / "train.jsonl").read_text(encoding="utf-8").splitlines()[0])
    expected = train_row["expected"]

    # Exact 2D call sequence inside <answer>
    exact_ans = (
        "<answer>[[\"mkdir(dir_name='notes')\", \"cd(folder='notes')\", "
        "\"echo(content='hello', file_name='a.txt')\"], [\"cat(file_name='a.txt')\"]]</answer>"
    )
    scores = BfclV3MultiTurnBenchmark.score_answer(exact_ans, expected, BfclV3MultiTurnBenchmark.scoring)
    assert scores == {"correct": 1, "exact_match": 1.0, "f1": 1.0}

    # Flat 1D equivalent sequence also earns full exact state + function credit
    flat_ans = (
        "<answer>[\"mkdir(dir_name='notes')\", \"cd(folder='notes')\", "
        "\"echo(content='hello', file_name='a.txt')\", \"cat(file_name='a.txt')\"]</answer>"
    )
    assert BfclV3MultiTurnBenchmark.score_answer(flat_ans, expected, BfclV3MultiTurnBenchmark.scoring) == {
        "correct": 1,
        "exact_match": 1.0,
        "f1": 1.0,
    }

    # Missing read-only verification call (`cat`) gives partial F1 but exact_match=0
    partial_ans = (
        "<answer>[[\"mkdir(dir_name='notes')\", \"cd(folder='notes')\", "
        "\"echo(content='hello', file_name='a.txt')\"]]</answer>"
    )
    partial_scores = BfclV3MultiTurnBenchmark.score_answer(partial_ans, expected, BfclV3MultiTurnBenchmark.scoring)
    assert partial_scores["correct"] == 0
    assert partial_scores["exact_match"] == 0.0
    assert 0.5 < partial_scores["f1"] < 1.0

    # Unparseable answer gets zero
    assert BfclV3MultiTurnBenchmark.score_answer("no json", expected, BfclV3MultiTurnBenchmark.scoring) == {
        "correct": 0,
        "exact_match": 0.0,
        "f1": 0.0,
    }


def test_bfcl_cli_session_isolation_and_error_filtering(tmp_path: Path) -> None:
    ds_dir = tmp_path / "bfcl_ds"
    prepare_bfcl_v3_multi_turn(
        ds_dir,
        cache_root=tmp_path / "cache",
        counts={"train": 1, "val": 1, "test": 1},
        mock=True,
    )
    cli = ds_dir / "env" / "bfcl_cli.py"
    work = tmp_path / "agent_cwd"
    work.mkdir()

    def run_cli(*args: str, task: str = "bfcl-mock-train-0") -> dict:
        proc = subprocess.run(
            [sys.executable, str(cli), "--task", task, *args],
            cwd=work,
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    tools = subprocess.run(
        [sys.executable, str(cli), "--task", "bfcl-mock-train-0", "--tools"],
        cwd=work,
        capture_output=True,
        text=True,
        check=True,
    )
    assert any(d["name"] == "mkdir" for d in json.loads(tools.stdout))

    r1 = run_cli("--call", "mkdir(dir_name='notes')")
    assert r1["executed"][0]["ok"] is True
    assert r1["calls_so_far"] == ["mkdir(dir_name='notes')"]

    # Exploratory failing call should report ok=False and NOT pollute calls_so_far
    r_bad = run_cli("--call", "cat(file_name='missing.txt')")
    assert r_bad["executed"][0]["ok"] is False
    assert r_bad["calls_so_far"] == ["mkdir(dir_name='notes')"]

    r2 = run_cli("--calls", json.dumps(["cd(folder='notes')", "echo(content='hello', file_name='a.txt')"]))
    assert len(r2["calls_so_far"]) == 3

    hist = run_cli("--history")
    assert hist["calls"] == [
        "mkdir(dir_name='notes')",
        "cd(folder='notes')",
        "echo(content='hello', file_name='a.txt')",
    ]

    other_task = "bfcl-mock-val-0"
    assert run_cli("--history", task=other_task)["calls"] == []
    other_call = "mkdir(dir_name='separate')"
    assert run_cli("--call", other_call, task=other_task)["calls_so_far"] == [other_call]
    run_cli("--reset")
    assert run_cli("--history")["calls"] == []
    assert run_cli("--history", task=other_task)["calls"] == [other_call]


def test_bfcl_v3_offline_cached_base_plus_long_context_preserves_prefix(tmp_path: Path) -> None:
    """Verify extending Test from 32 to 100 keeps train/val/test[:32] prefix identical."""
    from examples.jev_model_rsi.src.bfcl_v3_benchmark import prepare_bfcl_v3_multi_turn

    cache_root = tmp_path / "cache"
    bfcl_cache = cache_root / "bfcl_v3"
    (bfcl_cache / "func_source_code").mkdir(parents=True)
    (bfcl_cache / "multi_turn_func_doc").mkdir(parents=True)

    # Minimal valid func_source_code & func_doc fixtures for offline test
    src_dir = bfcl_cache / "func_source_code"
    (src_dir / "long_context.py").write_text("# placeholder\n", encoding="utf-8")
    (src_dir / "gorilla_file_system.py").write_text(
        "class GorillaFileSystem:\n"
        "    def _load_scenario(self, cfg, long_context=False):\n"
        "        self.cfg = cfg\n"
        "    def ls(self, a: bool = False):\n"
        "        return {'current_dir_content': ['a.txt']}\n",
        encoding="utf-8",
    )
    doc_dir = bfcl_cache / "multi_turn_func_doc"
    (doc_dir / "gorilla_file_system.json").write_text(
        json.dumps({"name": "ls", "description": "list", "parameters": {"type": "dict", "properties": {}}}) + "\n",
        encoding="utf-8",
    )
    # Create dummy files for remaining classes referenced by _CLASS_INFO
    for mod, cls, doc in [
        ("math_api", "MathAPI", "math_api.json"),
        ("message_api", "MessageAPI", "message_api.json"),
        ("posting_api", "TwitterAPI", "posting_api.json"),
        ("ticket_api", "TicketAPI", "ticket_api.json"),
        ("trading_bot", "TradingBot", "trading_bot.json"),
        ("travel_booking", "TravelAPI", "travel_booking.json"),
        ("vehicle_control", "VehicleControlAPI", "vehicle_control.json"),
    ]:
        (src_dir / f"{mod}.py").write_text(
            f"class {cls}:\n    def _load_scenario(self, cfg, long_context=False): pass\n",
            encoding="utf-8",
        )
        (doc_dir / doc).write_text(
            '{"name":"noop","description":"noop","parameters":{"type":"dict","properties":{}}}\n', encoding="utf-8"
        )

    def _write_split(filename: str, prefix: str, count: int) -> None:
        q_lines, a_lines = [], []
        for i in range(count):
            tid = f"{prefix}_{i}"
            q_lines.append(
                json.dumps(
                    {
                        "id": tid,
                        "involved_classes": ["GorillaFileSystem"],
                        "initial_config": {},
                        "question": [[{"role": "user", "content": f"task {tid}"}]],
                    }
                )
            )
            a_lines.append(json.dumps({"id": tid, "ground_truth": [["ls()"]]}))
        (bfcl_cache / filename).write_text("\n".join(q_lines) + "\n", encoding="utf-8")
        (bfcl_cache / f"possible_answer_{filename}").write_text("\n".join(a_lines) + "\n", encoding="utf-8")

    _write_split("BFCL_v3_multi_turn_base.json", "base", 4)
    _write_split("BFCL_v3_multi_turn_long_context.json", "lc", 4)

    out_small = tmp_path / "out_small"
    prepare_bfcl_v3_multi_turn(
        out_small,
        counts={"train": 1, "val": 1, "test": 2},
        seed=42,
        offline=True,
        cache_root=cache_root,
    )
    out_large = tmp_path / "out_large"
    prepare_bfcl_v3_multi_turn(
        out_large,
        counts={"train": 1, "val": 1, "test": 6},
        seed=42,
        offline=True,
        cache_root=cache_root,
    )

    def read_ids(path: Path) -> list[str]:
        lines = path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line)["task_id"] for line in lines if line.strip()]

    assert read_ids(out_small / "train.jsonl") == read_ids(out_large / "train.jsonl")
    assert read_ids(out_small / "val.jsonl") == read_ids(out_large / "val.jsonl")
    small_test = read_ids(out_small / "test.jsonl")
    large_test = read_ids(out_large / "test.jsonl")
    assert len(small_test) == 2
    assert len(large_test) == 6
    assert large_test[:2] == small_test
    assert all(tid.startswith("lc_") for tid in large_test[len(small_test) :])
