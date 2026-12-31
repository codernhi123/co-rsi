# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Zero-openjiuwen verification for Wallace RSI optional-extra isolation."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def test_wallace_imports_cleanly_without_openjiuwen_and_decouples_internals() -> None:
    import asyncio

    from corsi.algorithm.wallace.proposer.rails import CompactionRail

    # 1. model_client.py no longer hardcodes Wallace's private sentinel.
    mc_path = Path(__file__).resolve().parents[4] / "corsi/substrate/metering/model_client.py"
    assert "corsi-bound-model" not in mc_path.read_text(encoding="utf-8")

    # 2. CompactionRail takes explicit model, preserves it across fork_for_agent(), and only uses public rebind APIs.
    sentinel = SimpleNamespace(model_config=object(), model_client_config=object())
    other = object()
    rail = CompactionRail(model=sentinel)
    forked = rail.fork_for_agent()
    assert forked._bound_llm is sentinel
    assert rail.fork_for_agent(model=other)._bound_llm is other
    rail._context_engine_config = object()

    ctx_rebound: list[Any] = []
    pool_rebound: list[Any] = []
    private_rebound: list[Any] = []
    ctx = SimpleNamespace(
        agent=SimpleNamespace(
            _llm=other,
            context_engine=SimpleNamespace(
                _context_pool={
                    "other": SimpleNamespace(
                        _processors=[
                            SimpleNamespace(_model=None, rebind_model=lambda *, model=None: pool_rebound.append(model))
                        ]
                    )
                }
            ),
        ),
        context=SimpleNamespace(
            rebind_model=lambda cfg, *, model=None, model_config=None, model_client_config=None: (
                ctx_rebound.append(model) or True
            ),
            _processors=[
                SimpleNamespace(_model=None, rebind_model=lambda *, model=None: private_rebound.append(model) or True)
            ],
        ),
    )
    asyncio.run(rail.before_model_call(ctx))
    assert ctx_rebound == [sentinel]
    assert pool_rebound == []
    assert private_rebound == []

    # 3. Subprocess with openjiuwen blocked imports all Wallace modules cleanly,
    #    WallaceDigester works end-to-end without openjiuwen, and WallaceAgentProposer.normalize_config fails fast.
    script = """
import json
import sys
from types import SimpleNamespace

class _Blocker:
    def find_spec(self, fullname, path, target=None):
        if fullname == "openjiuwen" or fullname.startswith("openjiuwen."):
            raise ModuleNotFoundError("blocked openjiuwen", name=fullname)
        return None

sys.meta_path.insert(0, _Blocker())

import corsi.algorithm.wallace
import corsi.algorithm.wallace.orchestrator
import corsi.algorithm.wallace.edit_tools as et
import corsi.algorithm.wallace.operators.diagnose.wallace_digester as wd
import corsi.algorithm.wallace.operators.optimize.wallace_proposer as wp
import corsi.algorithm.wallace.proposer
import corsi.algorithm.wallace.proposer.api_reference as ar
import corsi.algorithm.wallace.proposer.model_bridge as mb
import corsi.algorithm.wallace.proposer.rails as rails
import corsi.algorithm.wallace.proposer.react as react
import corsi.algorithm.wallace.proposer.subagent as subagent
from corsi.contracts.models import DiagnoseInput, OperatorContext, ScopeView
from corsi.substrate.configuration import ConfigurationError

# openjiuwen-requiring components fail clearly on use.
for label, fn in (
    ("CompactionRail", lambda: rails.CompactionRail()),
    ("BoundOpenJiuwenModel", lambda: mb.BoundOpenJiuwenModel(object())),
    ("lookup_tool", lambda: ar.lookup_tool(layout="liteagent")),
    ("editor.tools", lambda: et.CandidateEditor(
        {"agent.yaml": b"prompts:\\n  system: prompts/system.md\\n", "prompts/system.md": b"hi\\n"},
        allowed_surfaces=("prompt_section",),
        layout="liteagent",
    ).tools()),
):
    try:
        fn()
    except ImportError as exc:
        assert "uv sync --extra openjiuwen" in str(exc), f"{label}: unexpected message {exc}"
    else:
        raise AssertionError(f"{label} did not raise ImportError without openjiuwen")

# WallaceAgentProposer.normalize_config must fail fast with ConfigurationError when openjiuwen is absent.
try:
    wp.WallaceAgentProposer.normalize_config({})
except ConfigurationError as exc:
    assert "openjiuwen" in str(exc).lower(), f"unexpected error: {exc}"
else:
    raise AssertionError("WallaceAgentProposer.normalize_config did not fail fast without openjiuwen")

# WallaceDigester must succeed end-to-end without openjiuwen using a plain BoundModel-like llm.
class _FakeBoundLLM:
    async def invoke(self, *, messages, **_kw):
        del messages
        return SimpleNamespace(content="No-openjiuwen concise digest.")

recorded = {}
digester = wd.WallaceDigester()
cand = ScopeView("snap-1", {"prompts/system.md": b"Seed prompt.\\n"})
rollout = {
    "snapshot_id": "snap-1",
    "split": "train",
    "items": [
        {
            "task_id": "t1",
            "status": "graded",
            "scores": {"correct": 0},
            "calls": [
                {
                    "stage": "execute",
                    "result": {
                        "output": {
                            "messages": [
                                {"role": "user", "content": "q"},
                                {"role": "assistant", "content": "wrong answer"},
                            ]
                        }
                    },
                }
            ],
        }
    ],
}
report = digester.run(
    DiagnoseInput(parent=cand, rollout=rollout, stage_notes={"wallace_primary_metric": "correct"}),
    OperatorContext(call_id="diag-no-oj", llm=_FakeBoundLLM(), record=lambda k, v: recorded.__setitem__(k, v)),
)
plan = json.loads(report.plan)
assert len(plan["succeeded"]) == 1 and plan["failed"] == [], f"unexpected plan: {plan}"
assert "wallace-digests" in recorded
"""
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


def test_wallace_digester_and_plan_do_not_import_openjiuwen_on_readonly_cwd(tmp_path: Path) -> None:
    """When openjiuwen IS installed, importing digester/proposer metadata or planning must not import openjiuwen
    or touch a read-only CWD."""
    ro_dir = tmp_path / "readonly_cwd"
    ro_dir.mkdir()
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    preset_yaml = cfg_dir / "wallace_preset.yaml"
    preset_yaml.write_text(
        "name: wallace-ro-cwd\n"
        "target:\n"
        "  kind: agent\n"
        "  backend: liteagent\n"
        "orchestrator:\n"
        "  preset: wallace\n"
        "evaluation:\n"
        "  benchmark:\n"
        "    use: searchqa\n"
        "    profile: smoke\n",
        encoding="utf-8",
    )
    script = f"""
import json
import sys
from types import SimpleNamespace

import corsi.algorithm.wallace.operators.diagnose.wallace_digester as wd
from corsi.algorithm.wallace.operators.optimize.wallace_proposer import WallaceAgentProposer
from corsi.algorithm.wallace.proposer import BoundChatModel, error_message
from corsi.application.plan import build_plan
from corsi.contracts.models import DiagnoseInput, OperatorContext, ScopeView

assert "openjiuwen" not in sys.modules, "openjiuwen was eagerly imported on module import"
assert BoundChatModel is not None and error_message(RuntimeError("x")) == "x"

class _FakeBoundLLM:
    async def invoke(self, *, messages, **_kw):
        del messages
        return SimpleNamespace(content="Read-only CWD concise digest.")

recorded = {{}}
report = wd.WallaceDigester().run(
    DiagnoseInput(
        parent=ScopeView("snap-1", {{"prompts/system.md": b"Seed.\\n"}}),
        rollout={{
            "snapshot_id": "snap-1",
            "split": "train",
            "items": [
                {{
                    "task_id": "t1",
                    "status": "graded",
                    "scores": {{"correct": 0}},
                    "calls": [
                        {{
                            "stage": "execute",
                            "result": {{"output": {{"messages": [{{"role": "user", "content": "q"}}, {{"role": "assistant", "content": "a"}}]}}}}
                        }}
                    ],
                }}
            ],
        }},
        stage_notes={{"wallace_primary_metric": "correct"}},
    ),
    OperatorContext(call_id="diag-ro", llm=_FakeBoundLLM(), record=lambda k, v: recorded.__setitem__(k, v)),
)
plan_json = json.loads(report.plan)
assert len(plan_json["succeeded"]) == 1 and plan_json["failed"] == []
assert "openjiuwen" not in sys.modules, "openjiuwen was imported by WallaceDigester"

normalized = WallaceAgentProposer.normalize_config({{}})
assert isinstance(normalized, dict)
assert "openjiuwen" not in sys.modules, "openjiuwen was imported by normalize_config"

built = build_plan({str(preset_yaml)!r})
assert built["orchestrator"]["use"] == "wallace"
assert "openjiuwen" not in sys.modules, "openjiuwen was imported by build_plan"
"""
    ro_dir.chmod(0o555)
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(ro_dir),
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        ro_dir.chmod(0o755)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert not (ro_dir / "logs").exists()
