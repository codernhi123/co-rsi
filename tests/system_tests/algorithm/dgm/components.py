# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline components for DGM system tests: staged Train eval, Val selection and resume."""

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

PROMPT = "prompts/system.md"


def recipe(config, tmp_path, **options):
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/dgm/recipe.yaml").read_text())
    config["orchestrator"] = overlay["orchestrator"]
    max_generation = options.pop("max_generation", 2)
    run_seed = options.pop("seed", 42)
    config["orchestrator"]["config"].update(
        {
            "selfimprove_size": 1,
            "selfimprove_workers": 1,
            "small_eval_size": 2,
            "medium_eval_size": 3,
            "test_more_threshold": 0.5,
            "full_eval_min_threshold": 0.75,
            "enable_meta_entries": False,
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
    seed = tmp_path / "seed" / PROMPT
    seed.parent.mkdir(parents=True)
    seed.write_text("Initial prompt\n", encoding="utf-8")
    config["target"]["include"] = [PROMPT]
    config["target"]["adapter"] = dict(module=__name__, name="Target")
    config["evaluation"]["benchmark"].update(module=__name__, name="StagedScoreBenchmark")
    config["worker"]["client"] = dict(module=__name__, name="Model")
    config["scope"] = dict(editable=[PROMPT], readonly=[], no_access=[])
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
        if "Applied Candidate Patch" in system:
            reply = json.dumps(dict(impact="Improved", improvements="Higher accuracy", regressions="None", score=2))
            return SimpleNamespace(content=f"```json\n{reply}\n```", usage_metadata=Usage(), response_model="offline")
        if "Candidate Implementation" in system:
            reply = json.dumps(
                dict(
                    log_summarization="Initial prompt fails medium/hard tasks.",
                    potential_improvements=["Upgrade prompt to v2"],
                    improvement_proposal="Upgrade prompt to improved strategy.",
                    implementation_suggestion="Write improved instructions into prompts/system.md.",
                    problem_description="Replace prompts/system.md with improved instructions.",
                )
            )
            return SimpleNamespace(content=f"```json\n{reply}\n```", usage_metadata=Usage(), response_model="offline")
        # Optimize call (direct_llm_patch)
        opt_count = sum(
            "Candidate Implementation" not in row[0]["content"] and "Applied Candidate Patch" not in row[0]["content"]
            for row in requests
        )
        marker = "IMPROVED_V1" if opt_count == 0 else "IMPROVED_V2"
        patch = json.dumps(
            dict(
                operations=[
                    dict(
                        op="write",
                        path=PROMPT,
                        content=f"Improved prompt {marker}\n",
                    )
                ]
            )
        )
        return SimpleNamespace(content=patch, usage_metadata=Usage(), response_model="offline")


class Target(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "dgm-test"))
        text = store.load(snapshot_id).files[PROMPT].content.decode()
        if "IMPROVED_V2" in text:
            score = 1.0
        elif "IMPROVED_V1" in text:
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


class SelfRefWorkerClient(OfflineModel):
    """Offline external-agent worker verifying dynamic worker_snapshot_id and failure handling."""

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
                        source_keys=sorted(worker_source_files or {}),
                    )
                )
                + "\n"
            )
        agent_src = (worker_source_files or {}).get("coding_agent.py", b"")
        if b"BROKEN_WORKER" in agent_src:
            from corsi.adapters.worker.container import CandidateWorkerError

            raise CandidateWorkerError("SyntaxError in candidate coding_agent.py")
        updated = dict(files or {})
        prior = updated.get(PROMPT, b"").decode("utf-8")
        if "IMPROVED_V1" in prior:
            updated[PROMPT] = b"Improved prompt IMPROVED_V2\n"
            updated["coding_agent.py"] = b"AGENT_V2\n"
        else:
            updated[PROMPT] = b"Improved prompt IMPROVED_V1\n"
            updated["coding_agent.py"] = b"BROKEN_WORKER\n"
        return dict(
            output="self-referential edit applied",
            files=updated,
            records=[dict(execution_completed=True, committed=True)],
            agent_usage=dict(
                usage=dict(input_tokens=15, output_tokens=7),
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
            objective="Self-referentially improve prompt and coding agent.",
        ),
    )
    agent_seed = tmp_path / "seed" / "coding_agent.py"
    agent_seed.write_text("AGENT_ROOT\n", encoding="utf-8")
    cfg["target"]["include"] = [PROMPT, "coding_agent.py"]
    cfg["worker"]["client"] = dict(
        module=__name__,
        name="SelfRefWorkerClient",
        config=dict(source="candidate_snapshot", worker_entry="coding_agent.py"),
    )
    cfg["scope"] = dict(editable=[PROMPT, "coding_agent.py"], readonly=[], no_access=[])
    return cfg
