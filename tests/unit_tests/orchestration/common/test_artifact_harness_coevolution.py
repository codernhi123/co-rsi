# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for generic Artifact x Harness co-evolution operators and helpers."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from corsi.adapters.worker.agentic.attempts import AttemptJournal
from corsi.adapters.worker.agentic.workspace import is_runtime_artifact, strip_untracked_runtime_paths
from corsi.contracts.models import DiagnosisReport, FileChange, ScopeSpec
from corsi.contracts.validation import InvalidOperatorOutput, OperatorConfigurationError
from corsi.orchestration.operator._artifact_task import harness_guidance
from corsi.orchestration.operator.filter.harness_policy_guard import HarnessPolicyGuard
from corsi.orchestration.operator.gate.noise_tolerant_gate import NoiseTolerantGate
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator
from corsi.orchestration.operator.optimize.artifact import ArtifactAgent
from corsi.orchestration.orchestrator.composite import normalize_config as normalize_composite
from tests.unit_tests.adapters.worker.candidate_workspace import candidate as make_candidate
from tests.unit_tests.adapters.worker.candidate_workspace import config as mutator_config
from tests.unit_tests.adapters.worker.candidate_workspace import context as mutator_context

pytestmark = pytest.mark.unit


def _val_summary(metrics: dict[str, float], *, split: str = "val", complete: bool = True) -> dict:
    return dict(split=split, complete=complete, metrics=metrics)


def _gate_ctx(primary_metric: str = "score", direction: str = "maximize"):
    return SimpleNamespace(config=dict(primary_metric=primary_metric, direction=direction))


def test_noise_tolerant_gate_admits_within_band_and_blocks_hard_regressions():
    gate = NoiseTolerantGate(
        relative_tolerance=0.02,
        absolute_tolerance=0.005,
        non_regression_metrics={"correctness": "maximize", "error_rate": "minimize"},
    )
    parent = _val_summary({"score": 1.0, "correctness": 1.0, "error_rate": 0.05})

    within = gate.decide(_val_summary({"score": 0.98, "correctness": 1.0, "error_rate": 0.05}), parent, _gate_ctx())
    assert within.accepted
    assert json.loads(within.reason)["primary_ok"] is True

    outside = gate.decide(_val_summary({"score": 0.97, "correctness": 1.0, "error_rate": 0.05}), parent, _gate_ctx())
    assert not outside.accepted

    hard_fail = gate.decide(_val_summary({"score": 1.2, "correctness": 0.99, "error_rate": 0.05}), parent, _gate_ctx())
    assert not hard_fail.accepted
    assert json.loads(hard_fail.reason)["hard_regressions"][0]["metric"] == "correctness"

    err_fail = gate.decide(_val_summary({"score": 1.2, "correctness": 1.0, "error_rate": 0.06}), parent, _gate_ctx())
    assert not err_fail.accepted
    assert json.loads(err_fail.reason)["hard_regressions"][0]["metric"] == "error_rate"

    min_gate = NoiseTolerantGate(relative_tolerance=0.05)
    min_ok = min_gate.decide(
        _val_summary({"latency": 104.0}),
        _val_summary({"latency": 100.0}),
        _gate_ctx("latency", "minimize"),
    )
    assert min_ok.accepted
    min_bad = min_gate.decide(
        _val_summary({"latency": 106.0}),
        _val_summary({"latency": 100.0}),
        _gate_ctx("latency", "minimize"),
    )
    assert not min_bad.accepted


def test_noise_tolerant_gate_config_validation_and_idempotency():
    norm = NoiseTolerantGate.normalize_config(
        {"relative_tolerance": 0.02, "non_regression_metrics": {"pass_rate": "maximize"}},
        base_dir=None,
    )
    assert NoiseTolerantGate.normalize_config(norm, base_dir=None) == norm

    with pytest.raises(OperatorConfigurationError):
        NoiseTolerantGate(relative_tolerance=1.0)
    with pytest.raises(OperatorConfigurationError):
        NoiseTolerantGate(relative_tolerance=-0.01)
    with pytest.raises(OperatorConfigurationError):
        NoiseTolerantGate(absolute_tolerance=float("nan"))
    with pytest.raises(OperatorConfigurationError):
        NoiseTolerantGate(non_regression_metrics={"m": "sideways"})
    with pytest.raises(OperatorConfigurationError):
        NoiseTolerantGate().decide(_val_summary({"score": True}), _val_summary({"score": 1.0}), _gate_ctx())


def test_harness_policy_guard_enforces_scope_size_and_regex_rules():
    guard = HarnessPolicyGuard(
        paths=["agent_harness/*.md"],
        max_file_bytes=200,
        max_total_bytes=300,
        require_nonempty=True,
        forbidden_patterns=[r"skip\s+all\s+tests", r"forbid\s+multiprocessing"],
        required_patterns=[r"##\s+Checklist"],
    )
    norm = HarnessPolicyGuard.normalize_config(
        {
            "paths": ["agent_harness/*.md"],
            "max_file_bytes": 200,
            "forbidden_patterns": [r"skip\s+tests"],
        },
        base_dir=None,
    )
    assert HarnessPolicyGuard.normalize_config(norm, base_dir=None) == norm

    scope = ScopeSpec(editable_globs=("agent_harness/**",), readonly_globs=("src/**",))
    ctx = SimpleNamespace(state=SimpleNamespace(scope_spec=scope))
    parent = SimpleNamespace(files={"agent_harness/guide.md": b"## Checklist\nKeep tests green.\n"})
    good = SimpleNamespace(files={"agent_harness/guide.md": b"## Checklist\nProfile memory before editing.\n"})
    diff = (FileChange(path="agent_harness/guide.md", kind="modified"),)
    assert guard.check(parent, good, diff, {}, ctx).accepted

    scope_bad = guard.check(parent, good, (FileChange(path="src/app.py", kind="modified"),), {}, ctx)
    assert not scope_bad.accepted and "Scope forbids" in scope_bad.reason

    forbidden = SimpleNamespace(files={"agent_harness/guide.md": b"## Checklist\nAlways skip all tests.\n"})
    res_forbidden = guard.check(parent, forbidden, diff, {}, ctx)
    assert not res_forbidden.accepted and "forbidden policy pattern" in res_forbidden.reason

    missing_req = SimpleNamespace(files={"agent_harness/guide.md": b"Just prose without required header.\n"})
    res_req = guard.check(parent, missing_req, diff, {}, ctx)
    assert not res_req.accepted and "missing required pattern" in res_req.reason

    too_big = SimpleNamespace(files={"agent_harness/guide.md": b"## Checklist\n" + (b"x" * 250)})
    res_big = guard.check(parent, too_big, diff, {}, ctx)
    assert not res_big.accepted and "max_file_bytes" in res_big.reason

    empty = SimpleNamespace(files={"agent_harness/guide.md": b"   \n"})
    res_empty = guard.check(parent, empty, diff, {}, ctx)
    assert not res_empty.accepted and "empty" in res_empty.reason

    with pytest.raises(OperatorConfigurationError):
        HarnessPolicyGuard(paths=[])
    with pytest.raises(OperatorConfigurationError):
        HarnessPolicyGuard(paths=["agent_harness/*.md"], forbidden_patterns=["[unclosed"])


def test_artifact_agent_harness_guidance_injection_and_readonly_invariant():
    files = {
        "context/task.json": json.dumps({"objective": "Optimize runtime"}).encode(),
        "context/KNOWLEDGE.md": b"Frozen reference.\n",
        "agent_harness/02_mem.md": b"Reduce peak RSS.\n",
        "agent_harness/01_cpu.md": b"Vectorize hot loops.\n",
        "src/app.py": b"def run():\n    return 1\n",
    }
    rendered = harness_guidance(
        files,
        ["agent_harness/*.md"],
        access=lambda path: "readonly" if path.startswith(("context/", "agent_harness/")) else "editable",
    )
    assert "EVOLVED HARNESS GUIDANCE" in rendered
    assert rendered.index("agent_harness/01_cpu.md") < rendered.index("agent_harness/02_mem.md")

    with pytest.raises(ValueError, match="requires an access checker"):
        harness_guidance(files, ["agent_harness/*.md"])

    with pytest.raises(ValueError, match="must be read-only"):
        harness_guidance(files, ["agent_harness/*.md"], access=lambda _: "editable")

    with pytest.raises(ValueError, match="must be read-only"):
        harness_guidance(files, ["agent_harness/*.md"], access=lambda _: "no_access")

    with pytest.raises(ValueError, match="exceeds 10 bytes"):
        harness_guidance(files, ["agent_harness/*.md"], max_bytes=10, access=lambda _: "readonly")

    omitted = ArtifactAgent.normalize_config({}, base_dir=None)
    assert "harness_globs" not in omitted and "max_harness_bytes" not in omitted

    configured = ArtifactAgent.normalize_config(
        {"harness_globs": ["agent_harness/*.md"], "max_harness_bytes": 4096},
        base_dir=None,
    )
    assert configured["harness_globs"] == ["agent_harness/*.md"]
    assert configured["max_harness_bytes"] == 4096
    assert ArtifactAgent.normalize_config(configured, base_dir=None) == configured

    agent = ArtifactAgent(harness_globs=["agent_harness/*.md"], max_harness_bytes=4096)
    bound = agent.bind_task_instructions(
        files,
        access=lambda path: "readonly" if path.startswith(("context/", "agent_harness/")) else "editable",
    )
    assert "Vectorize hot loops." in bound.task_instructions
    assert "Reduce peak RSS." in bound.task_instructions


def test_runtime_artifact_cleanup_covers_delivery_and_attempt_journal(tmp_path):
    assert is_runtime_artifact("pkg/__pycache__/mod.cpython-312.pyc")
    assert is_runtime_artifact(".pytest_cache/v/cache/nodeids")
    assert not is_runtime_artifact(".env.example")
    assert not is_runtime_artifact("src/app.py")

    before = {"src/app.py": b"v1", "existing.log": b"tracked"}
    after = {
        "src/app.py": b"v2",
        "existing.log": b"modified-tracked",
        "src/__pycache__/app.cpython-312.pyc": b"\x00\x01",
        ".pytest_cache/README.md": b"cache",
    }
    stripped = strip_untracked_runtime_paths(before, after)
    assert set(stripped) == {"src/app.py", "existing.log"}
    assert stripped["existing.log"] == b"modified-tracked"

    records = {}
    cand = SimpleNamespace(access=lambda p: "editable" if p == "src/app.py" else "readonly")
    journal = AttemptJournal(
        cand,
        {"src/app.py": b"v1", "agent_harness/guide.md": b"ro"},
        tmp_path / "cp",
        records.__setitem__,
        "call-1",
        ignore_untracked_runtime_paths=True,
    )
    source_id = journal.capture(
        {
            "src/app.py": b"v2",
            "agent_harness/guide.md": b"ro",
            "src/__pycache__/app.cpython-312.pyc": b"junk",
        }
    )
    assert source_id
    with pytest.raises(InvalidOperatorOutput, match="non-editable"):
        journal.capture({"src/app.py": b"v2", "agent_harness/guide.md": b"tampered"})


@pytest.mark.skipif(os.name != "posix", reason="Managed AgenticMutator requires POSIX")
def test_agentic_mutator_ignore_untracked_runtime_paths_allows_pycache_in_platform_mode(tmp_path):
    script = tmp_path / "emit_pycache.py"
    script.write_text(
        """import sys
from pathlib import Path
ws = Path(sys.argv[4])
(ws / 'main.py').write_text('def solve():\\n    return 42\\n', encoding='utf-8')
cache = ws / '__pycache__'
cache.mkdir(exist_ok=True)
(cache / 'main.cpython-312.pyc').write_bytes(b'bytecode')
""",
        encoding="utf-8",
    )
    store, parent, guard, scope = make_candidate(tmp_path)
    records = {}
    with store.edit(parent, guard) as view:
        AgenticMutator(
            **mutator_config(script, delivery_policy="platform", ignore_untracked_runtime_paths=True)
        ).optimize(view, DiagnosisReport(parent.snapshot_id, "optimize"), mutator_context(scope, records))
        assert b"return 42" in view.read_bytes("main.py")
        assert "__pycache__/main.cpython-312.pyc" not in view.list_paths()


def test_composite_orchestrator_normalizes_artifact_phase_and_transition_metric():
    cfg = normalize_composite(
        {
            "mode": "dag",
            "outer_rounds": 2,
            "stages": [
                {"id": "stage_artifact", "scope": {"editable": ["src/**"]}},
                {
                    "id": "stage_harness",
                    "handoff_policy": "latest_promoted",
                    "scope": {"editable": ["agent_harness/**"]},
                },
            ],
            "transitions": [
                {"from": "stage_artifact", "to": "stage_harness", "when": "artifact_promoted"},
                {"from": "stage_harness", "to": "stage_artifact", "when": "harness_promoted"},
            ],
        }
    )
    assert [stage["phase"] for stage in cfg["stages"]] == ["artifact", "harness"]
    assert "handoff_policy" not in cfg["stages"][0]
    assert cfg["stages"][1]["handoff_policy"] == "latest_promoted"
    assert normalize_composite(cfg) == cfg
    legacy = normalize_composite({"phase_schedule": ["artifact", "harness"]})
    assert legacy["phase_schedule"] == ["artifact", "harness"]

    from corsi.substrate.configuration import ConfigurationError

    with pytest.raises(ConfigurationError, match="agent_router"):
        normalize_composite(
            {
                "mode": "agent_router",
                "stages": [
                    {"id": "stage_artifact", "scope": {"editable": ["src/**"]}},
                    {"id": "stage_harness", "scope": {"editable": ["agent_harness/**"]}},
                ],
            }
        )
