# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Local HotpotQA MemEvolve fixtures (declarative + LiteAgent provider_code modes)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import yaml

from corsi.adapters.benchmark.hotpotqa.data import build_local, write_local_dataset
from corsi.algorithm.memevolve import validator
from corsi.algorithm.memevolve.policy import (
    AGENT_CONFIG_PATH,
    MEMORY,
    POLICY,
    RAIL_PATH,
    retrieve,
)
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.recipe import make_config
from tests.support.recipe_components import OfflineModel, Usage
from tests.support.recipe_components import Target as BaseTarget

MODULE = "tests.fixtures.memevolve_hotpotqa_smoke"


class Target(BaseTarget):
    """Declarative offline HotpotQA target reading memory/entries.json and memory/retrieval.json."""

    def execute(self, snapshot_id, task, *, timeout):
        store = SnapshotStore(Path(self.runtime.get("directory")), FileRules(lambda _: True, "memevolve-smoke"))
        files = store.load(snapshot_id).files
        entries = json.loads(files.get(MEMORY).content)
        policy = json.loads(files.get(POLICY).content)
        retrieved = retrieve("bridge town", entries, policy)
        correct = retrieved == ["bridge town: check both passages"]
        return dict(
            status="completed",
            answer="42" if correct else "wrong",
            output=None,
            elapsed=0.01,
            token_usage=dict(complete=True, usage=dict(input_tokens=20, output_tokens=2)),
        )


class Worker(OfflineModel):
    """Deterministic worker for declarative MemEvolve (Phase 1 Analyze + Phase 2 Content & Policy)."""

    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        system_text = messages[0].get("content", "")
        if "Self-Evolving Memory System Analysis Agent" in system_text:
            content = (
                "### PART 1: IMPLEMENTATION ANALYSIS\nCurrent overlap retrieval misses phrase matches.\n"
                "### PART 2: STRENGTHS AND WEAKNESSES\nWrong answers when phrase order matters.\n"
                "### PART 3: IMPROVEMENT RECOMMENDATIONS\nSwitch to phrase ranking with limit=1.\n"
                "READY_TO_GENERATE"
            )
        elif "Distill" in system_text:
            content = json.dumps(["bridge old town", "bridge town: check both passages"])
        else:
            inputs = json.loads(messages[1].get("content"))
            content = json.dumps(dict(ranking="phrase" if inputs.get("slot") == 0 else "overlap", limit=1))
        return SimpleNamespace(content=content, usage_metadata=Usage(), response_model="offline")


class ProviderCodeTarget(BaseTarget):
    """Offline target that dynamically loads and runs evolved LiteAgent rails/memory.py."""

    def execute(self, snapshot_id, task, *, timeout):
        store = SnapshotStore(Path(self.runtime.get("directory")), FileRules(lambda _: True, "memevolve-provider"))
        snap = store.load(snapshot_id)
        files = snap.files
        agent_cfg = yaml.safe_load(files[AGENT_CONFIG_PATH].content.decode("utf-8"))
        system_prompt = files["prompts/system.md"].content.decode("utf-8")
        if "memory" in (agent_cfg.get("rails") or []) and RAIL_PATH in files:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for rel, entry in files.items():
                    target = root / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(entry.content)
                spec = importlib.util.spec_from_file_location(f"_memevolve_test_rail_{snapshot_id[:8]}", root / RAIL_PATH)
                mod = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = mod
                spec.loader.exec_module(mod)
                rail = mod.Rail()
                raw_input = getattr(task, "public_input", None)
                if isinstance(raw_input, dict):
                    question_text = str(raw_input.get("question") or raw_input.get("prompt") or raw_input)
                else:
                    question_text = str(raw_input or getattr(task, "question", "") or "bridge town")
                bundle = SimpleNamespace(root=root, system_prompt=system_prompt)
                ctx = SimpleNamespace(workspace=bundle, question=question_text, turn=1, tool_history=[])
                rail.init(SimpleNamespace(config={"context": ctx}))
                system_prompt = bundle.system_prompt

        if "SMOKE_FAIL_MARKER" in system_prompt:
            return dict(
                status="completed",
                answer="wrong",
                output=None,
                elapsed=0.05,
                token_usage=dict(complete=False, usage={}),
            )
        has_bridge_rule = "bridge passages" in system_prompt.lower()
        has_fast_tag = "FAST_ROUTING" in system_prompt
        tokens = dict(input_tokens=16, output_tokens=2) if has_fast_tag else dict(input_tokens=28, output_tokens=4)
        return dict(
            status="completed",
            answer="42" if has_bridge_rule else "wrong",
            output=None,
            elapsed=0.01 if has_fast_tag else 0.03,
            token_usage=dict(complete=True, usage=tokens),
        )


def _evolved_rail_code(*, marker: str = "") -> str:
    return validator.DEFAULT_MEMORY_RAIL_TEMPLATE.replace(
        'heading="Retrieved Memory Guidance"',
        f'heading="Retrieved Memory Guidance {marker}"' if marker else 'heading="Retrieved Memory Guidance"',
    )


class ProviderCodeWorker(OfflineModel):
    """Deterministic worker for provider_code MemEvolve (Analyze + Generate + Repair)."""

    behavior = "standard"

    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        system_text = messages[0].get("content", "")
        user_text = messages[1].get("content", "")
        behavior = self.behavior

        if "Self-Evolving Memory System Analysis Agent" in system_text:
            content = (
                "### PART 1: IMPLEMENTATION ANALYSIS\nBaseline has no active memory rail.\n"
                "### PART 2: STRENGTHS AND WEAKNESSES\nMisses bridge passage synthesis.\n"
                "### PART 3: IMPROVEMENT RECOMMENDATIONS\nAdd BM25 BEGIN/IN memory rail.\n"
                "READY_TO_GENERATE"
            )
        elif "fixing static validation issues" in system_text:
            content = json.dumps({"provider_code": _evolved_rail_code(marker="FAST_ROUTING")})
        else:
            slot_0 = "Candidate Slot: 0" in user_text
            if behavior == "repair" and slot_0:
                bad_code = (
                    "import subprocess\n"
                    "from runtime.rail_base import AgentRail\n"
                    "class Rail(AgentRail):\n"
                    "    def init(self, agent): pass\n"
                )
                content = json.dumps(
                    {
                        "system_name": "repaired_fast_memory",
                        "design_summary": "Fast BM25 memory rail repaired after static check.",
                        "provider_code": bad_code,
                        "memory_store": {
                            "schema_version": 1,
                            "entries": [
                                {
                                    "id": "m1",
                                    "title": "Bridge",
                                    "content": "Check both bridge passages for the town number.",
                                    "phase": "both",
                                    "tags": ["bridge", "town"],
                                    "importance": 1.2,
                                }
                            ],
                        },
                    }
                )
            elif behavior == "smoke_fail" and slot_0:
                content = json.dumps(
                    {
                        "system_name": "smoke_bad_memory",
                        "design_summary": "Triggers smoke accounting failure.",
                        "provider_code": _evolved_rail_code(marker="SMOKE_FAIL_MARKER"),
                        "memory_store": {
                            "schema_version": 1,
                            "entries": [{"id": "m1", "content": "bridge town note", "phase": "both"}],
                        },
                    }
                )
            elif slot_0:
                content = json.dumps(
                    {
                        "system_name": "fast_bridge_memory",
                        "design_summary": "Compact BM25 BEGIN/IN memory rail.",
                        "provider_code": _evolved_rail_code(marker="FAST_ROUTING"),
                        "memory_store": {
                            "schema_version": 1,
                            "entries": [
                                {
                                    "id": "m1",
                                    "title": "Bridge",
                                    "content": "Verify both bridge passages before returning the town number.",
                                    "phase": "both",
                                    "tags": ["bridge", "town"],
                                    "importance": 1.5,
                                }
                            ],
                        },
                    }
                )
            else:
                content = json.dumps(
                    {
                        "system_name": "verbose_bridge_memory",
                        "design_summary": "Slower valid memory rail.",
                        "provider_code": _evolved_rail_code(),
                        "memory_store": {
                            "schema_version": 1,
                            "entries": [
                                {
                                    "id": "m1",
                                    "title": "Bridge",
                                    "content": "Verify both bridge passages before returning the town number.",
                                    "phase": "both",
                                    "tags": ["bridge", "town"],
                                    "importance": 1.0,
                                }
                            ],
                        },
                    }
                )
        return SimpleNamespace(content=content, usage_metadata=Usage(), response_model="offline")


class RepairProviderCodeWorker(ProviderCodeWorker):
    behavior = "repair"


class SmokeFailProviderCodeWorker(ProviderCodeWorker):
    behavior = "smoke_fail"


def _write_hotpot_dataset(destination: Path, *, train_count: int = 4, val_count: int = 1, test_count: int = 1) -> None:
    files = {}
    for split, count in (("train", train_count), ("val", val_count), ("test", test_count)):
        path = destination / f"{split}.jsonl"
        with path.open("w", encoding="utf-8") as stream:
            for index in range(count):
                item = f"{split}-{index}"
                print(
                    json.dumps(
                        dict(
                            id=item,
                            question=f"What is the bridge town number for {item}?",
                            answer="42",
                            context=[[item, ["The number is 42."]]],
                        )
                    ),
                    file=stream,
                )
        files[split] = path
    manifest, payloads = build_local(files, "hotpot_answer_em_f1", cancelled=lambda: False)
    write_local_dataset(destination / "dataset", manifest, payloads)


def prepare(destination: Path) -> Path:
    """Prepare declarative MemEvolve smoke fixture (backward-compatible)."""
    destination.mkdir()
    config = make_config(destination)
    memory = destination / "seed/memory"
    memory.mkdir()
    (destination / "seed" / MEMORY).write_text("[]\n", encoding="utf-8")
    (destination / "seed" / POLICY).write_text('{"ranking":"overlap","limit":2}\n', encoding="utf-8")
    _write_hotpot_dataset(destination)
    config.get("target").update(include=[MEMORY, POLICY], adapter=dict(module=MODULE, name="Target"))
    config.get("scope").update(editable=[MEMORY, POLICY])
    config.get("worker").update(client=dict(module=MODULE, name="Worker"))
    config.get("loop").update(max_attempts=2)
    config.get("evaluation").update(
        primary_metric="correct",
        benchmark=dict(
            module="corsi.adapters.benchmark.hotpotqa.benchmark",
            name="HotpotQA",
            config=dict(manifest="dataset/manifest.json"),
        ),
    )
    fragment = Path(__file__).resolve().parents[2] / "corsi/algorithm/memevolve/recipe.yaml"
    method = yaml.safe_load(fragment.read_bytes()).get("orchestrator")
    method.get("config").update(batch_size=2, candidates=2, finalists=2, resample=1)
    config.update(name="memevolve-hotpotqa-smoke", orchestrator=method)
    recipe = destination / "recipe.yaml"
    recipe.write_text(yaml.safe_dump(config), encoding="utf-8")
    return recipe


def prepare_provider_code(
    destination: Path,
    *,
    behavior: str = "standard",
    orchestrator_overrides: dict | None = None,
) -> Path:
    """Prepare LiteAgent-structured provider_code MemEvolve smoke fixture."""
    destination.mkdir()
    config = make_config(destination)
    seed = destination / "seed"
    (seed / "prompts").mkdir(parents=True, exist_ok=True)
    (seed / "rails").mkdir(parents=True, exist_ok=True)
    (seed / "middleware").mkdir(parents=True, exist_ok=True)
    (seed / "prompts/system.md").write_text("You are a careful QA assistant.\n", encoding="utf-8")
    (seed / AGENT_CONFIG_PATH).write_text(
        "prompts:\n  system: prompts/system.md\nrails: []\n",
        encoding="utf-8",
    )
    _write_hotpot_dataset(destination, train_count=4, val_count=1, test_count=1)
    config.get("target").update(
        include=["prompts/system.md", AGENT_CONFIG_PATH, "rails/**", "middleware/**"],
        adapter=dict(module=MODULE, name="ProviderCodeTarget"),
    )
    config.get("scope").update(
        editable=["rails/**", "middleware/**", AGENT_CONFIG_PATH],
        readonly=["prompts/system.md"],
    )
    worker_name = {
        "standard": "ProviderCodeWorker",
        "repair": "RepairProviderCodeWorker",
        "smoke_fail": "SmokeFailProviderCodeWorker",
    }[behavior]
    config.get("worker").update(client=dict(module=MODULE, name=worker_name))
    config.get("loop").update(max_attempts=2)
    config.get("evaluation").update(
        primary_metric="correct",
        benchmark=dict(
            module="corsi.adapters.benchmark.hotpotqa.benchmark",
            name="HotpotQA",
            config=dict(manifest="dataset/manifest.json"),
        ),
    )
    fragment = Path(__file__).resolve().parents[2] / "corsi/algorithm/memevolve/recipe.yaml"
    method = yaml.safe_load(fragment.read_bytes()).get("orchestrator")
    method.get("config").update(
        batch_size=2,
        candidates=2,
        finalists=2,
        resample=1,
        evolution_mode="provider_code",
        **(orchestrator_overrides or {}),
    )
    config.update(name=f"memevolve-provider-{behavior}", orchestrator=method)
    recipe = destination / "recipe.yaml"
    recipe.write_text(yaml.safe_dump(config), encoding="utf-8")
    return recipe


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    print(prepare(parser.parse_args().destination.resolve()))
