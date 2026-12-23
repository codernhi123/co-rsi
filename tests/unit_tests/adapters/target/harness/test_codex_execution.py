# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Behavior evidence for registered Codex resources, subprocess and Responses wire."""

import json

import pytest

from corsi.application.experiment import load_experiment
from corsi.harness.codex import materialize_benchmark
from corsi.harness.codex.runner import CodexAdapter
from corsi.substrate.sandbox.gateways.chat import handler
from corsi.substrate.sandbox.gateways.responses import ResponsesGateway
from tests.support.codex_provider import events, provider, serve


def test_retired_snapshot_rejected_before_model_dispatch(tmp_path):
    candidate = materialize_benchmark(tmp_path / "candidate")
    (candidate / "python_core").mkdir()
    (candidate / "python_core/loop.py").write_text("legacy candidate")
    with provider([events("unexpected")]) as (url, requests):
        with pytest.raises(ValueError, match="Python-core Codex snapshots are retired"):
            CodexAdapter(dict(model_name="test", api_key="test", base_url=url)).run_task(
                candidate, "run selected version", tmp_path
            )
        assert not requests


def test_public_agent_target_uses_codex_candidates_and_rejects_invalid_resources(tmp_path, monkeypatch):
    pytest.importorskip("openai_codex")
    from types import SimpleNamespace

    import yaml

    from corsi.adapters.shared import broker_task as broker_target
    from corsi.adapters.target.harness.agent import AgentTarget
    from corsi.contracts.models import ScopeSpec
    from corsi.harness.registry import harness
    from corsi.substrate.metering.external_usage import collect_usage
    from corsi.substrate.storage.scope_guard import ScopeGuard
    from corsi.substrate.storage.snapshot_store import (
        FileRules,
        FileState,
        SnapshotStore,
        build_snapshot,
    )

    monkeypatch.setenv("MODEL_NAME", "fixture-codex")
    seed = tmp_path / "codex-base.yaml"
    seed.write_text(
        yaml.safe_dump(
            {
                "name": "codex-exec",
                "target": {"kind": "agent", "backend": "codex", "system_prompt": ""},
                "orchestrator": {"use": "evaluation", "operators": {}},
                "loop": {"max_attempts": 0, "run_seed": 42},
                "evaluation": {"benchmark": {"use": "hello_world", "config": {"seed": 42, "counts": {"test": 1}}}},
            }
        )
    )
    config = load_experiment(seed)["config"]["target"]["runtime"]
    target = AgentTarget(tmp_path / "run", "codex-snapshots", dict(config, backend="codex"))
    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "codex-test"))
    source = materialize_benchmark(tmp_path / "seed")
    original = (source / "AGENTS.md").read_bytes()
    task = SimpleNamespace(
        public_input={"prompt": "Return the version marker."},
        task_id="same-task",
        content_id="same-content",
        repetition=0,
    )
    with provider([events("VERSION_A"), events("VERSION_B")]) as (url, requests):

        async def local_broker(adapter, resources, question, context):
            working = tmp_path / ("task-" + str(len(requests)))
            working.mkdir()
            gateway = ResponsesGateway(
                dict(
                    llm=dict(adapter.llm_config, base_url=url, api_key="fixture"),
                    max_calls=3,
                    timeout=10,
                    downstream_sse=True,
                    allow_web_search=adapter.allow_web_search,
                ),
                working / "audit",
            )
            with serve(handler(gateway)) as routed:
                inner = CodexAdapter(
                    dict(adapter.llm_config, base_url=routed),
                    timeout=10,
                    allow_web_search=adapter.allow_web_search,
                    _isolated_task=True,
                )
                answer, steps, _, error = await inner.arun_task(resources, question, working, context)
                return answer, steps, collect_usage(gateway.audit["records"]), error

        monkeypatch.setattr(broker_target, "run_task", local_broker)
        for label in ("A", "B"):
            files = {
                p.relative_to(source).as_posix(): FileState(p.read_bytes()) for p in source.rglob("*") if p.is_file()
            }
            files[harness("codex").instruction_file] = FileState(("NATIVE_VERSION_" + label).encode())
            target.validate_candidate(files)
            snapshot = store.save(build_snapshot(files))
            result = target.execute(snapshot.snapshot_id, task, timeout=15)
            assert result["output"]["snapshot_id"] == snapshot.snapshot_id
            assert result["output"]["answer"] == "VERSION_" + label
            assert result["token_usage"]["complete"]
            assert "NATIVE_VERSION_" + label in json.dumps(requests[-1][1])
            assert not any(t["type"] in ("web_search", "web_search_preview") for t in requests[-1][1]["tools"])
        assert len(requests) == 2
        with store.edit(snapshot, ScopeGuard(ScopeSpec(["config.toml"]))) as candidate:
            (candidate.path / "config.toml").write_text('model = "unauthorized"')
            with pytest.raises(ValueError, match="may only activate local plugins"):
                store.create_candidate(snapshot, candidate, validate=target.validate_candidate)
        assert len(requests) == 2
    assert (source / "AGENTS.md").read_bytes() == original
    assert (source / "AGENTS.md").read_bytes() == b""
