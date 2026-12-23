"""Offline datasets for hybrid acceptance and scoring tests."""

import json
from pathlib import Path
from shutil import copyfile
from typing import Any

from examples.jev_model_rsi.src.bfcl_v3_benchmark import (
    _CLI_SCRIPT,
    BfclV3MultiTurnBenchmark,
    _format_task_prompt,
    _write_self_contained_runtime,
)
from examples.jev_model_rsi.src.local_corpus_benchmark import LocalCorpusHotpotQA, _slugify


def prepare_mock_bfcl(out_dir: Path) -> Path:
    out_dir = Path(out_dir).resolve()
    manifest_path = out_dir / "manifest.json"
    if manifest_path.is_file():
        return manifest_path

    env_dir = out_dir / "env"
    tasks_dir = env_dir / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    _write_self_contained_runtime(env_dir)
    (env_dir / "bfcl_cli.py").write_text(_CLI_SCRIPT, encoding="utf-8")

    pkg_dirs = [
        env_dir / "bfcl_eval",
        env_dir / "bfcl_eval" / "eval_checker",
        env_dir / "bfcl_eval" / "eval_checker" / "multi_turn_eval",
        env_dir / "bfcl_eval" / "eval_checker" / "multi_turn_eval" / "func_source_code",
    ]
    for d in pkg_dirs:
        d.mkdir(parents=True, exist_ok=True)
        (d / "__init__.py").write_text("", encoding="utf-8")
    source = Path(__file__).resolve().parents[1] / "fixtures/bfcl/gorilla_file_system.py"
    copyfile(source, pkg_dirs[-1] / source.name)
    mock_docs = [
        {
            "name": "cd",
            "parameters": {"properties": {"folder": {"type": "string"}}, "required": ["folder"]},
        },
        {
            "name": "mkdir",
            "parameters": {"properties": {"dir_name": {"type": "string"}}, "required": ["dir_name"]},
        },
        {
            "name": "echo",
            "parameters": {
                "properties": {"content": {"type": "string"}, "file_name": {"type": "string"}},
                "required": ["content"],
            },
        },
        {
            "name": "cat",
            "parameters": {"properties": {"file_name": {"type": "string"}}, "required": ["file_name"]},
        },
        {
            "name": "mv",
            "parameters": {
                "properties": {"source": {"type": "string"}, "destination": {"type": "string"}},
                "required": ["source", "destination"],
            },
        },
    ]
    mock_specs = {
        "train": (
            "bfcl-mock-train-0",
            ["Create folder 'notes', go inside it, and write 'hello' into 'a.txt'.", "Read 'a.txt' to verify."],
            [
                ["mkdir(dir_name='notes')", "cd(folder='notes')", "echo(content='hello', file_name='a.txt')"],
                ["cat(file_name='a.txt')"],
            ],
        ),
        "val": (
            "bfcl-mock-val-0",
            ["Create folder 'logs' and write 'ok' into 'run.log'.", "Move 'run.log' into 'logs'."],
            [
                ["mkdir(dir_name='logs')", "echo(content='ok', file_name='run.log')"],
                ["mv(source='run.log', destination='logs')"],
            ],
        ),
        "test": (
            "bfcl-mock-test-0",
            ["Create folder 'work' and enter it.", "Write 'done' into 'status.txt' and read it."],
            [
                ["mkdir(dir_name='work')", "cd(folder='work')"],
                ["echo(content='done', file_name='status.txt')", "cat(file_name='status.txt')"],
            ],
        ),
    }
    split_rows: dict[str, list[dict[str, Any]]] = {}
    for split, (tid, turns, gt) in mock_specs.items():
        task_meta = {
            "task_id": tid,
            "involved_classes": ["GorillaFileSystem"],
            "initial_config": {"GorillaFileSystem": {"root": {}}},
            "turns": turns,
            "func_docs": mock_docs,
        }
        (tasks_dir / f"{tid}.json").write_text(json.dumps(task_meta, indent=2), encoding="utf-8")
        expected = {
            "task_id": tid,
            "involved_classes": ["GorillaFileSystem"],
            "initial_config": {"GorillaFileSystem": {"root": {}}},
            "ground_truth": gt,
            "env_dir": str(env_dir),
        }
        row = {
            "task_id": tid,
            "group": f"{tid}-g0",
            "prompt": _format_task_prompt(tid, turns, mock_docs),
            "expected": json.dumps(expected),
            "grading": BfclV3MultiTurnBenchmark.scoring,
        }
        split_rows[split] = [row]
        (out_dir / f"{split}.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

    manifest = {
        "schema_version": 1,
        "dataset": BfclV3MultiTurnBenchmark.dataset,
        "scoring": BfclV3MultiTurnBenchmark.scoring,
        "env_dir": str(env_dir),
        "mock": True,
        "counts": {k: len(v) for k, v in split_rows.items()},
        "files": {k: f"{k}.jsonl" for k in split_rows},
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest_path


def prepare_mock_hotpotqa(out_dir: Path) -> Path:
    out_dir = out_dir.resolve()
    manifest_path = out_dir / "manifest.json"
    if manifest_path.is_file():
        return manifest_path
    corpus_dir = out_dir / "corpus"
    corpus_dir.mkdir(parents=True, exist_ok=True)
    docs = {
        "Alpha City": "Alpha City is the capital of Mocklandia, founded by Jane Mock.",
        "Jane Mock": "Jane Mock was born in 1984 in Beta Town.",
        "Gamma River": "Gamma River flows north of Beta Town.",
    }
    for idx, (title, body) in enumerate(sorted(docs.items()), start=1):
        (corpus_dir / f"doc_{idx:04d}_{_slugify(title)}.txt").write_text(
            f"Title: {title}\n\n{body}\n", encoding="utf-8"
        )
    split_rows = {
        "train": [
            {
                "task_id": "lc-hp-train-0",
                "group": "lc-hp-train-g0",
                "prompt": "Corpus: $CORSI_CORPUS_DIR\nQ: Where was the founder of Alpha City born?",
                "expected": json.dumps(["Beta Town"]),
                "grading": LocalCorpusHotpotQA.scoring,
            }
        ],
        "val": [
            {
                "task_id": "lc-hp-val-0",
                "group": "lc-hp-val-g0",
                "prompt": "Corpus: $CORSI_CORPUS_DIR\nQ: Which river flows north of Jane Mock's birthplace?",
                "expected": json.dumps(["Gamma River"]),
                "grading": LocalCorpusHotpotQA.scoring,
            }
        ],
        "test": [
            {
                "task_id": "lc-hp-test-0",
                "group": "lc-hp-test-g0",
                "prompt": "Corpus: $CORSI_CORPUS_DIR\nQ: In what year was the founder of Alpha City born?",
                "expected": json.dumps(["1984"]),
                "grading": LocalCorpusHotpotQA.scoring,
            }
        ],
    }
    for split, rows in split_rows.items():
        (out_dir / f"{split}.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
            encoding="utf-8",
        )
    manifest = {
        "schema_version": 1,
        "dataset": LocalCorpusHotpotQA.dataset,
        "scoring": LocalCorpusHotpotQA.scoring,
        "corpus_dir": str(corpus_dir),
        "corpus_doc_count": len(docs),
        "counts": {k: len(v) for k, v in split_rows.items()},
        "files": {k: f"{k}.jsonl" for k in split_rows},
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest_path
