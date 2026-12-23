# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared Paper case files and prepared runs."""

from corsi.adapters.benchmark.paper.benchmark import PaperJudgeBenchmark
from corsi.contracts.benchmark import Task
from corsi.contracts.models import FileState
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.unit_tests.examples.paper_refinement.seed_files import CASE, case_files

RUN_ID = "run-paper-test"
EXTRA = b"\n\\paragraph{Ablation.} We additionally report the latency at 8192 tokens in the appendix.\n"


def make_paper_run(tmp_path):
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "test"))
    files = {p: FileState(b) for p, b in case_files().items()}
    root = store.save(build_snapshot(files))
    longer = dict(
        files,
        **{"sections/conclusion.tex": FileState(files["sections/conclusion.tex"].content + EXTRA)},
    )
    child = store.save(build_snapshot(longer, parent=root))
    config = PaperJudgeBenchmark.resolve_config(
        dict(paper=str(CASE), fake_judge={}, l1_samples=2, judge_backoff_s=0), base_dir=tmp_path
    )
    prepared = PaperJudgeBenchmark.prepare(config, None)
    runtime = dict(
        directory=str(tmp_path),
        run_id=RUN_ID,
        root_id=root.snapshot_id,
        prepared=prepared,
    )
    tasks = {t["task_id"]: Task(**t) for t in prepared["tasks"]}
    return dict(
        dir=tmp_path,
        root=root,
        child=child,
        config=config,
        prepared=prepared,
        runtime=runtime,
        tasks=tasks,
    )
