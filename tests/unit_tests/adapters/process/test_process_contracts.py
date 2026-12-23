# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated process-group child cleanup and bounded output-limit process reaping contracts."""

import os
import sys
import unittest
from tempfile import TemporaryDirectory

import pytest

from corsi.contracts.models import DiagnosisReport
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.harness.liteagent import materialize
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator
from corsi.substrate.process.supervision import ProcessRun
from tests.unit_tests.adapters.worker.candidate_workspace import alive, candidate, config, context

_RUNTIME = """import asyncio,json
from pathlib import Path
async def run(**request):
    root=Path(request['runs_root'])/'run_fixture'
    root.mkdir(parents=True)
    events=[{'kind':'run_start','question':request['question']},
            {'kind':'model_usage','role':'primary','turn':1,'usage':{'prompt_tokens':3,'completion_tokens':2,'total_tokens':5}},
            {'kind':'assistant','content':'observed audit-key'}]
    (root/'trace.jsonl').write_text(
        ''.join(json.dumps(event)+'\\n' for event in events)+'{"incomplete":',
        encoding='utf-8',
    )
    if request.get('working_dir'):
        (Path(request['working_dir'])/'ready').write_text('ready')
    await asyncio.sleep(60)
"""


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


@pytest.mark.parametrize("mode", ["hang", "background"])
@pytest.mark.skipif(os.name != "posix", reason="Process-group cleanup requires POSIX")
def test_timeout_and_success_both_stop_background_children(tmp_path, script, mode, monkeypatch):
    pid_file = tmp_path / "child.pid"
    monkeypatch.setenv("AGENTIC_TEST_PID_FILE", str(pid_file))
    store, parent, guard, scope = candidate(tmp_path)
    with store.edit(parent, guard) as view:
        mutator = AgenticMutator(**config(script, mode=mode, timeout=5))
        if mode == "hang":
            with pytest.raises(InvalidOperatorOutput):
                mutator.optimize(view, DiagnosisReport(parent.snapshot_id, "fix"), context(scope, {}))
            assert view.read_bytes("main.py") == parent.files["main.py"].content
        else:
            mutator.optimize(view, DiagnosisReport(parent.snapshot_id, "fix"), context(scope, {}))
    assert pid_file.exists(), "The child must actually start for cleanup evidence"
    assert not alive(int(pid_file.read_text()))


class AuditTests(unittest.IsolatedAsyncioTestCase):
    def source(self, root):
        source = materialize(root / "candidate")
        (source / "runtime/agent.py").write_text(_RUNTIME, encoding="utf-8")
        return source

    async def test_protocol_output_limit_reaps_process_and_keeps_bounded_prefix(self):
        for fd in (1, 2):
            with self.subTest(fd=fd), TemporaryDirectory() as temporary:
                run = ProcessRun()
                with self.assertRaisesRegex(RuntimeError, "AgentOutputLimitExceeded"):
                    await run.execute(
                        [
                            sys.executable,
                            "-c",
                            f"import os,time; os.write({fd}, b'x'*100000); time.sleep(60)",
                        ],
                        b"",
                        cwd=temporary,
                        env=dict(os.environ),
                        timeout=5,
                        output_limit=128,
                        fail_on_output_limit=True,
                    )
                self.assertLessEqual(len(run.stdout), 128)
                self.assertLessEqual(len(run.stderr), 128)
                self.assertTrue(run.state["scope_closed"])
                self.assertTrue(run.state["process_exited"])
                self.assertIsNone(run.cleanup_error)
