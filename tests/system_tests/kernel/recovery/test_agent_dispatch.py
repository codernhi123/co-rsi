# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Actual CLI subprocess delivery and Scope enforcement, without paid model calls."""

import os

import pytest

from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator
from tests.unit_tests.adapters.worker.candidate_workspace import alive, config

pytestmark = pytest.mark.replay_e2e


@pytest.fixture
def script(tmp_path):
    path = tmp_path / "fake_agent.py"
    path.write_text(
        """import json,os,re,sys,time,subprocess
from pathlib import Path
backend,mode=sys.argv[1:3]
args=sys.argv[3:]
if backend=='codex':
 prompt=sys.stdin.read(); workspace=Path(args[args.index('--cd')+1])
elif backend=='workswarm':
 prompt=Path(args[args.index('--_prompt-file')+1]).read_text(); workspace=Path(re.search(r'WORKSPACE: (.+)',prompt)[1])
 assert Path.cwd()!=workspace
 (Path.cwd()/'memory.db').write_text('Runtime metadata, not source delivery')
elif backend=='pi':
 prompt=Path(re.match(r'Read (.+) and complete',args[-1])[1]).read_text(); workspace=Path.cwd()
else:
 prompt=Path(args[0]).read_text(); workspace=Path(args[1])
assert 'DIAGNOSIS:' in prompt and 'ATTEMPT HISTORY:' in prompt
assert 'not visible' not in prompt
assert 'CORSI_CANNBENCH_PASSWORD' not in os.environ
print('echo secret='+os.environ.get('EXTRA_TEST_TOKEN','absent'))
if mode!='unchanged':
 (workspace/'main.py').write_text('def solve():\\n    return 2\\n')
 (workspace/'new.py').write_text('# new source\\n')
 if (workspace/'old.py').exists(): (workspace/'old.py').unlink()
if mode=='readonly': (workspace/'reference.txt').write_text('tampered')
if mode=='forbidden': (workspace/'hidden.py').write_text('unauthorized')
if mode=='symlink': os.symlink('main.py',workspace/'link.py')
if mode in ('hang','background'):
 child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])
 Path(os.environ['AGENTIC_TEST_PID_FILE']).write_text(str(child.pid))
 if mode=='hang': time.sleep(60)
if mode=='exit': sys.exit(7)
if backend=='codex': print(json.dumps({'type':'turn.failed' if mode=='protocol_error' else 'turn.completed'}))
if backend=='pi': print(json.dumps({'type':'error' if mode=='protocol_error' else 'agent_end'}))
""",
        encoding="utf-8",
    )
    return path


@pytest.mark.skipif(os.name != "posix", reason="Kernel requires POSIX")
@pytest.mark.usefixtures("direct_evaluation")
def test_kernel_records_unknown_usage_and_resume_does_not_dispatch_again(tmp_path, script):
    from tests.support.operator_pipeline import make_kernel, spec

    kernel, root = make_kernel(tmp_path, max_attempts=2)
    kernel.model = None
    kernel.config["model"] = None
    cfg = AgenticMutator.normalize_config(config(script), base_dir=None)
    kernel.operators["optimize"] = spec("corsi.orchestration.operator.optimize.agentic_mutator", "AgenticMutator", **cfg)
    result = kernel.run(root)
    assert result["attempts"][0]["terminal"]["event"]["status"] == "promoted"
    assert result["attempts"][1]["terminal"]["event"]["status"] == "no_change"
    assert kernel.meter.summary(purpose="worker_usage")["unknown_call_counts"] == 2
    assert result["usage"]["unmetered"] > 2
    before = len(kernel.archive.history())
    assert kernel.run(root) == result and len(kernel.archive.history()) == before
    assert len(list(kernel.executor.directory.glob("*/artifacts/agentic-session.json"))) == 2


@pytest.mark.skipif(os.name != "posix", reason="POSIX parent-death supervision")
def test_outer_stage_timeout_also_kills_nested_agent_children(tmp_path, script, monkeypatch):
    from tests.support.operator_pipeline import make_kernel, spec

    pid_file = tmp_path / "child.pid"
    monkeypatch.setenv("AGENTIC_TEST_PID_FILE", str(pid_file))
    kernel, root = make_kernel(tmp_path, max_attempts=1)
    kernel.model = None
    kernel.config["model"] = None
    kernel.config["stage_timeout"] = 5
    cfg = AgenticMutator.normalize_config(config(script, mode="hang", timeout=60), base_dir=None)
    kernel.operators["optimize"] = spec("corsi.orchestration.operator.optimize.agentic_mutator", "AgenticMutator", **cfg)
    result = kernel.run(root)
    terminal = result["attempts"][0]["terminal"]["event"]
    assert terminal["status"] == "failed" and "candidate" not in terminal
    assert pid_file.exists() and not alive(int(pid_file.read_text()))
    assert kernel.meter.summary(purpose="worker_usage")["unknown_call_counts"] == 1
    assert result["usage"]["unmetered"] > 1
