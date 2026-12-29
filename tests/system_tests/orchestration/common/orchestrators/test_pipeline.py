# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real managed phases overlap generation with Validation and replay decisions."""

import json
import time
from pathlib import Path

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.substrate.configuration import fields
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.recipe_components import Target as BaseTarget

pytestmark = pytest.mark.replay_e2e


class Mutation:
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {}, ("signals",))

    def __init__(self, signals):
        self.signals = Path(signals)

    def optimize(self, candidate, diagnosis, ctx):
        step = ctx.config["step"]
        if step == 1:
            end = time.monotonic() + 120
            while not (self.signals / "evaluating-0").exists():
                if time.monotonic() > end:
                    raise TimeoutError("First Validation never overlapped next optimization")
                time.sleep(0.01)
        candidate.write_bytes("solver.py", f"# candidate {step}\ndef solve(): return {step + 2}\n".encode())
        (self.signals / f"generated-{step}").touch()


class Target(BaseTarget):
    execution_timeout = 180

    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        source = SnapshotStore(directory, FileRules(lambda _: True, "pipeline-test")).load(snapshot_id)
        text = source.files["solver.py"].content.decode()
        if task.split == "val" and text.startswith("# candidate 0"):
            (directory.parent / "evaluating-0").touch()
            end = time.monotonic() + 120
            while not (directory.parent / "generated-1").exists():
                if time.monotonic() > end:
                    raise TimeoutError("Next optimization never overlapped first Validation")
                time.sleep(0.01)
        namespace = {}
        exec(text, namespace)
        with (directory.parent / "executions.jsonl").open("a") as stream:
            stream.write(json.dumps(dict(snapshot=snapshot_id, split=task.split)) + "\n")
        return dict(status="completed", output=namespace["solve"](), elapsed=0.01)


@pytest.mark.parametrize("interrupt", [None, "pipeline:decision-committed", "promotion:committed"])
def test_pipeline_overlaps_and_recovers_with_validated_parents(
    recipe_config,
    tmp_path,
    local_component_checks,
    interrupt,
):
    config = recipe_config
    config["worker"] = None
    config["target"]["adapter"] = dict(module=__name__, name="Target")
    config["orchestrator"].update(use="pipeline", config=dict(max_pending_candidates=2, evaluation_workers=1))
    config["orchestrator"]["operators"]["optimize"] = dict(
        module=__name__,
        name="Mutation",
        config=dict(signals=str(tmp_path)),
    )
    config["loop"].update(max_attempts=5, scheduling=dict(quotas=dict(search=dict(frontier=3), compute=dict(slots=3))))
    config["loop"].update(stage_timeout=180, total_timeout=1200)
    config["evaluation"].update(execution_timeout=180, total_timeout=400)
    config["orchestrator"]["operators"]["gate"]["config"] = dict(strict=True)
    recipe = normalize_recipe(config, base_dir=tmp_path)
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        root = run.root_id
        if interrupt:

            def checkpoint(label):
                if label == interrupt:
                    raise InterruptedError(label)

            run._kernel.checkpoint = checkpoint
            with pytest.raises(InterruptedError, match=interrupt):
                run.run()
        else:
            run.run()
    with resume_run(directory) as run:
        result = run.run()
        archive = run._kernel.archive
        terminals = [archive.get(f"attempt-{i}:terminal")["event"] for i in range(5)]
        assert len(terminals) == 5
        assert all(t["status"] == "promoted" for t in terminals)
        from corsi.kernel.dispatch.worker import decode

        first = decode(run._kernel.journal.get("call:attempt-1:select:identity")["input"])
        assert [v.snapshot_id for v in first["versions"]] == [root]
        later = [decode(run._kernel.journal.get(f"call:attempt-{i}:select:identity")["input"]) for i in range(2, 5)]
        assert any(item["versions"][-1].snapshot_id != root for item in later)
        assert result["reason"] == "attempt_limit"
    assert (tmp_path / "evaluating-0").exists()
    receipts = sorted((directory / "receipts").glob("*.json"))
    assert len(receipts) == 5
    assert all(p.with_suffix(".ready").exists() for p in receipts)
    before = (tmp_path / "executions.jsonl").read_bytes()
    with resume_run(directory) as run:
        run.run()
    assert (tmp_path / "executions.jsonl").read_bytes() == before


class ParallelMutation(Mutation):
    def edit(self, workspace, request, ctx):
        from corsi.contracts.models import DiagnosisReport, EditReceipt

        diagnosis = DiagnosisReport(
            parent_snapshot_id=workspace.parent_id,
            summary=getattr(request, "instruction", "") or getattr(request, "summary", ""),
        )
        self.optimize(
            workspace,
            diagnosis,
            ctx,
            evolution_tree=getattr(request, "evolution_tree", None),
            shared_workspace=getattr(request, "shared_workspace", None),
        )
        return EditReceipt(summary=diagnosis.summary[:200])

    def optimize(self, candidate, diagnosis, ctx, *, evolution_tree=None, shared_workspace=None):
        from corsi.contracts.validation import InvalidOperatorOutput

        step = ctx.config["step"]
        (self.signals / f"entered-{step}").touch()
        if step < 4:
            end = time.monotonic() + 180
            while not all((self.signals / f"entered-{i}").exists() for i in range(4)):
                if time.monotonic() > end:
                    raise TimeoutError("Four independent generation workers did not overlap")
                time.sleep(0.02)
        if step == 2:
            raise InvalidOperatorOutput("Controlled failed delivery must not consume quota")
        index = Path(evolution_tree["path"])
        public = json.loads(index.read_text())
        assert public["run_id"] == ctx.config["run_id"]
        shared = Path(shared_workspace["path"])
        assert (shared / "references/docs/guide.txt").read_text() == "frozen reference"
        import base64

        ctx.record(
            "workspace-contribution",
            dict(files={"note.txt": base64.b64encode(f"implementation {step}".encode()).decode()}),
        )
        (self.signals / f"shared-{step}.json").write_text(
            json.dumps([p.relative_to(shared).as_posix() for p in shared.rglob("note.txt")])
        )
        (self.signals / f"index-{step}.json").write_text(json.dumps(public))
        super().optimize(candidate, diagnosis, ctx)


class ParallelTarget(Target):
    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        source = SnapshotStore(directory, FileRules(lambda _: True, "pipeline-test")).load(snapshot_id)
        if task.split == "val" and source.files["solver.py"].content.startswith(b"# candidate 0"):
            (directory.parent / "evaluating-0").touch()
            end = time.monotonic() + 180
            while not (directory.parent / "generated-4").exists():
                if time.monotonic() > end:
                    raise TimeoutError("Evaluation queue blocked replenishment of generation workers")
                time.sleep(0.02)
        return super().execute(snapshot_id, task, timeout=timeout)


@pytest.mark.parametrize("interrupt", [False, True], ids=["continuous", "recover"])
def test_four_generation_workers_refill_and_drain_exact_delivery_quota(
    recipe_config,
    tmp_path,
    local_component_checks,
    interrupt,
):
    config = recipe_config
    config["worker"] = None
    config["target"]["adapter"] = dict(module=__name__, name="ParallelTarget")
    references = tmp_path / "references"
    references.mkdir()
    (references / "guide.txt").write_text("frozen reference")
    config["execution"] = dict(
        parallelism=4,
        advancement="independent",
        replenish_after="delivery",
        limits=dict(evaluation_workers=1),
        max_deliveries=9,
        workspace=dict(references=dict(docs=str(references)), contributions=True),
    )
    config["orchestrator"]["operators"]["optimize"] = dict(
        module=__name__, name="ParallelMutation", config=dict(signals=str(tmp_path))
    )
    config["orchestrator"]["operators"]["gate"]["config"] = dict(strict=True)
    config["loop"].update(
        max_attempts=20,
        scheduling=dict(quotas=dict(search=dict(frontier=7), compute=dict(slots=7))),
        stage_timeout=240,
        total_timeout=2400,
    )
    config["evaluation"].update(execution_timeout=240, total_timeout=600)
    recipe = normalize_recipe(config, base_dir=tmp_path)
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        root = run.root_id
        run_id = run._kernel.archive.run_id
        if interrupt:

            def checkpoint(label):
                if (
                    label == "execution:decision-committed"
                    and len(run._kernel.archive.query(kind="snapshot_recorded")) >= 4
                ):
                    raise InterruptedError("after several deliveries")

            run._kernel.checkpoint = checkpoint
            with pytest.raises(InterruptedError, match="after several deliveries"):
                run.run()
        else:
            run.run()
    if interrupt:
        import hashlib
        import shutil
        import tempfile

        public_root = Path(tempfile.gettempdir()) / ("corsi-shared-" + hashlib.sha256(run_id.encode()).hexdigest()[:16])
        assert public_root.parent == Path(tempfile.gettempdir()) and public_root.name.startswith("corsi-shared-")
        shutil.rmtree(public_root)
    with resume_run(directory) as run:
        result = run.run()
        archive = run._kernel.archive
        terminals = archive.query(kind="attempt_finished")
        candidates = [r for r in archive.query(kind="snapshot_recorded") if r["event"].get("attempt_id")]
        assert len(candidates) == 9
        assert len(terminals) == 10  # One failed delivery was replaced.
        assert sum(r["event"]["status"] == "failed" for r in terminals) == 1
        assert next(r["event"] for r in terminals if r["event"]["status"] == "failed")["stage"] == "optimize"
        assert result["reason"] == "delivery_limit"
        from corsi.kernel.dispatch.worker import decode

        for i in range(4):
            selection = decode(run._kernel.journal.get(f"call:attempt-{i}:select:identity")["input"])
            assert [v.snapshot_id for v in selection["versions"]] == [root]
    summary = json.loads((directory / "evolution-summary.json").read_text())
    assert summary["delivered"] == 9
    assert all(node["phase"] == "finished" for node in summary["attempts"])
    assert any(node.get("direction") for node in summary["attempts"])
    assert (tmp_path / "evaluating-0").exists() and (tmp_path / "generated-4").exists()
    assert len(list(tmp_path.glob("index-*.json"))) == 9
    assert any(json.loads(p.read_text()) for p in tmp_path.glob("shared-*.json"))
    assert all(not json.loads((tmp_path / f"shared-{i}.json").read_text()) for i in (0, 1, 3))
    before = (tmp_path / "executions.jsonl").read_bytes()
    with resume_run(directory) as run:
        run.run()
    assert before == (tmp_path / "executions.jsonl").read_bytes()
