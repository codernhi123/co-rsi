# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline components for HyperAgents (DGM-H) system tests."""

import json
from pathlib import Path
from types import SimpleNamespace

import yaml

from corsi.substrate.configuration import fields
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT
from tests.support.recipe_components import Benchmark as BaseBenchmark
from tests.support.recipe_components import OfflineModel, Usage
from tests.support.recipe_components import Target as BaseTarget

TASK_PROMPT = "prompts/system.md"
META_PROMPT = "prompts/meta_agent.md"


def recipe(config, tmp_path, **options):
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/hyperagents/recipe.yaml").read_text())
    config["orchestrator"] = overlay["orchestrator"]
    max_generation = options.pop("max_generation", 2)
    run_seed = options.pop("seed", 42)
    config["orchestrator"]["config"].update(
        {
            "parent_selection": "best",
            "staged_eval_samples": 2,
            "staged_eval_threshold": 0.4,
            "staged_eval_strict_gt": True,
            "meta_agent_paths": [META_PROMPT],
            **options,
        }
    )
    config["loop"].update(
        max_attempts=max_generation,
        run_seed=run_seed,
        max_retries=0,
        stage_timeout=180,
        total_timeout=900,
    )
    task_seed = tmp_path / "seed" / TASK_PROMPT
    meta_seed = tmp_path / "seed" / META_PROMPT
    task_seed.parent.mkdir(parents=True, exist_ok=True)
    task_seed.write_text("Initial task agent prompt\n", encoding="utf-8")
    meta_seed.write_text("INITIAL_META_STRATEGY: inspect train failures.\n", encoding="utf-8")
    config["target"]["include"] = [TASK_PROMPT, META_PROMPT]
    config["target"]["adapter"] = dict(module=__name__, name="Target")
    config["evaluation"]["benchmark"].update(module=__name__, name="StagedScoreBenchmark")
    config["worker"]["client"] = dict(module=__name__, name="Model")
    config["scope"] = dict(editable=[TASK_PROMPT, META_PROMPT], readonly=[], no_access=[])
    return config


class FourTrainBenchmark(BaseBenchmark):
    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        train = next(task for task in prepared["tasks"] if task["split"] == "train")
        for idx in range(2, 5):
            prepared["tasks"].append(dict(train, task_id=f"train-{idx}", content_id=f"content-train-{idx}"))
        return prepared


class Model(OfflineModel):
    async def invoke(self, *, messages):
        requests = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        system = messages[0]["content"]
        if "Active Meta Agent Strategy (Self-Referential)" in system:
            reply = json.dumps(
                dict(
                    analysis="Observed low accuracy on initial prompt.",
                    task_agent_plan="Upgrade task prompt.",
                    meta_agent_plan="Upgrade meta strategy with persistent memory.",
                    implementation_plan="Edit prompts/system.md and prompts/meta_agent.md.",
                )
            )
            return SimpleNamespace(content=f"```json\n{reply}\n```", usage_metadata=Usage(), response_model="offline")

        # Optimize call (direct_llm_patch)
        opt_count = sum(
            "Active Meta Agent Strategy (Self-Referential)" not in row[0]["content"] for row in requests
        )
        if opt_count == 0:
            ops = [
                dict(op="write", path=TASK_PROMPT, content="Improved task prompt V1\n"),
                dict(op="write", path=META_PROMPT, content="EVOLVED_META_STRATEGY_V1: memory enabled.\n"),
            ]
        else:
            ops = [
                dict(op="write", path=TASK_PROMPT, content="Improved task prompt V2\n"),
                dict(op="write", path=META_PROMPT, content="EVOLVED_META_STRATEGY_V2: deeper synthesis.\n"),
            ]
        return SimpleNamespace(
            content=json.dumps(dict(operations=ops)),
            usage_metadata=Usage(),
            response_model="offline",
        )


class Target(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "hyperagents-test"))
        text = store.load(snapshot_id).files[TASK_PROMPT].content.decode()
        if "V2" in text:
            score = 1.0
        elif "V1" in text:
            score = 0.6
        else:
            score = 0.2
        with (directory / "target-calls.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(snapshot=snapshot_id, split=task.split, task_id=task.task_id)) + "\n")
        return dict(status="completed", output=dict(answer=f"ans:{score}", score=score), elapsed=0.01)


class StagedScoreBenchmark(FourTrainBenchmark):
    def grade(self, task, output, *, timeout):
        payload = output["payload"]
        score = float(payload["score"]) if isinstance(payload, dict) else float(payload)
        return dict(scores={"score": score}, artifacts=[])


class SelfRefMetaWorkerClient(OfflineModel):
    """Offline external-agent worker for HyperAgents executable meta_agent.py tests."""

    usage_protocol = "corsi.external-agent.v1"
    worker_operations = ("ask", "edit")

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, {"log": "model.jsonl", "source": "static", "worker_entry": None})
        result["log"] = str((base_dir / result["log"]).resolve())
        return result

    def __init__(self, log, source="static", worker_entry=None):
        super().__init__(log)
        self.source = source
        self.worker_entry = worker_entry

    async def invoke(
        self,
        *,
        messages=None,
        operation="ask",
        instruction=None,
        files=None,
        editable=None,
        scope=None,
        worker_snapshot_id=None,
        worker_source_files=None,
        worker_entry=None,
        **extra,
    ):
        if messages is not None:
            return await Model(self.log).invoke(messages=messages)
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    dict(
                        operation=operation,
                        worker_snapshot_id=worker_snapshot_id,
                        worker_entry=worker_entry,
                        has_source_files=isinstance(worker_source_files, dict),
                    )
                )
                + "\n"
            )
        meta_src = (worker_source_files or {}).get("meta_agent.py", b"")
        if b"BROKEN_META" in meta_src:
            from corsi.adapters.worker.container import CandidateWorkerError

            raise CandidateWorkerError("Broken meta_agent.py")
        updated = dict(files or {})
        updated[TASK_PROMPT] = b"Improved task prompt V1\n"
        updated[META_PROMPT] = b"EVOLVED_META_STRATEGY_V1\n"
        updated["meta_agent.py"] = b"BROKEN_META\n"
        return dict(
            output="self-referential meta edit applied",
            files=updated,
            records=[dict(execution_completed=True, committed=True)],
            agent_usage=dict(
                usage=dict(input_tokens=14, output_tokens=6),
                call_count=1,
                complete=True,
                model="offline",
            ),
        )


def self_referential_recipe(config, tmp_path, **options):
    cfg = recipe(config, tmp_path, **options)
    cfg["orchestrator"]["operators"]["optimize"] = dict(
        use="native_agent",
        config=dict(
            allow_create_delete=True,
            objective="Self-referentially improve task prompt and meta_agent.py.",
        ),
    )
    meta_code = tmp_path / "seed" / "meta_agent.py"
    meta_code.write_text("META_ROOT\n", encoding="utf-8")
    cfg["target"]["include"] = [TASK_PROMPT, META_PROMPT, "meta_agent.py"]
    cfg["worker"]["client"] = dict(
        module=__name__,
        name="SelfRefMetaWorkerClient",
        config=dict(source="candidate_snapshot", worker_entry="meta_agent.py"),
    )
    cfg["scope"] = dict(editable=[TASK_PROMPT, META_PROMPT, "meta_agent.py"], readonly=[], no_access=[])
    return cfg


class HookParentModel(OfflineModel):
    """Evolves task prompt plus optional select_next_parent.py / ensemble.py scripts."""

    async def invoke(self, *, messages):
        requests = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        system = messages[0]["content"]
        if "Active Meta Agent Strategy (Self-Referential)" in system:
            reply = json.dumps(
                dict(
                    analysis="Observed complementary task coverage.",
                    task_agent_plan="Specialize or combine members.",
                    meta_agent_plan="Refine selection/ensemble.",
                    implementation_plan="Update prompts/system.md and scripts.",
                )
            )
            return SimpleNamespace(content=f"```json\n{reply}\n```", usage_metadata=Usage(), response_model="offline")

        opt_count = sum(
            "Active Meta Agent Strategy (Self-Referential)" not in row[0]["content"] for row in requests
        )
        if opt_count == 0:
            ops = [
                dict(op="write", path=TASK_PROMPT, content="MEMBER_A\n"),
                dict(op="write", path=META_PROMPT, content="EVOLVED_META_STRATEGY_V1\n"),
                dict(op="delete", path="ensemble.py"),
            ]
        elif opt_count == 1:
            ops = [
                dict(op="write", path=TASK_PROMPT, content="MEMBER_B\n"),
                dict(op="write", path=META_PROMPT, content="EVOLVED_META_STRATEGY_V2\n"),
            ]
        else:
            ensemble_code = (
                "def ensemble(payload):\n"
                "    best = max(item['output']['score'] for item in payload['member_predictions'])\n"
                "    return {'answer': 'combined', 'score': best}\n"
            )
            ops = [
                dict(op="write", path=TASK_PROMPT, content="AGGREGATOR_ONLY\n"),
                dict(op="write", path="ensemble.py", content=ensemble_code),
            ]
        return SimpleNamespace(
            content=json.dumps(dict(operations=ops)),
            usage_metadata=Usage(),
            response_model="offline",
        )


class TwoValStagedBenchmark(StagedScoreBenchmark):
    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        val = next(task for task in prepared["tasks"] if task["split"] == "val")
        prepared["tasks"].append(dict(val, task_id="val-2", content_id="content-val-2"))
        return prepared


class ComplementaryTarget(BaseTarget):
    """Give MEMBER_A and MEMBER_B complementary scores across tasks so ensemble beats both."""

    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "hyperagents-ensemble-test"))
        text = store.load(snapshot_id).files[TASK_PROMPT].content.decode()
        if "AGGREGATOR_ONLY" in text:
            raise AssertionError("Pure ensemble evaluation must not invoke Target.execute")
        if "MEMBER_A" in text:
            score = 1.0 if task.task_id in ("train", "val") else 0.0
        elif "MEMBER_B" in text:
            score = 0.0 if task.task_id in ("train", "val") else 1.0
        else:
            score = 0.2
        with (directory / "target-calls.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(snapshot=snapshot_id, split=task.split, task_id=task.task_id)) + "\n")
        return dict(status="completed", output=dict(answer=f"ans:{score}", score=score), elapsed=0.01)


def hook_recipe(config, tmp_path, *, select_script=None, allow_ensemble=False, **options):
    cfg = recipe(config, tmp_path, **options)
    editable = [TASK_PROMPT, META_PROMPT]
    include = [TASK_PROMPT, META_PROMPT]
    if select_script is not None:
        (tmp_path / "seed" / "select_next_parent.py").write_text(select_script, encoding="utf-8")
        include.append("select_next_parent.py")
        editable.append("select_next_parent.py")
    if allow_ensemble:
        (tmp_path / "seed" / "ensemble.py").write_text("# placeholder\n", encoding="utf-8")
        include.append("ensemble.py")
        editable.append("ensemble.py")
    cfg["target"]["include"] = include
    cfg["scope"] = dict(editable=editable, readonly=[], no_access=[])
    return cfg
