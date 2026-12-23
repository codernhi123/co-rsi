# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated worker usage ledger, CLI stdin delivery, stream observer, and file tool boundaries."""

import json
import os
import sqlite3
import sys
import uuid
from io import BytesIO

import pytest

from corsi.adapters.worker.agentic.native_usage import session_usage
from corsi.adapters.worker.client import AgentClient, format_messages_instruction
from corsi.contracts.models import DiagnosisReport
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator
from corsi.substrate.sandbox.gateways.chat import read_chat_stream
from tests.unit_tests.adapters.worker.candidate_workspace import candidate, context

USAGE = dict(prompt_tokens=4, completion_tokens=2, total_tokens=6)


def test_agentic_session_counts_usage_from_request_ledger(tmp_path):
    sid = str(uuid.uuid4())
    directory = tmp_path / ".jiuwenswarm/agent/sessions" / sid
    directory.mkdir(parents=True)
    path = directory / "session_token_usage.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE usage_events(request_id TEXT PRIMARY KEY, category TEXT, "
            "input_tokens INTEGER, output_tokens INTEGER)"
        )
        db.executemany(
            "INSERT INTO usage_events VALUES(?,?,?,?)",
            [("r1", "main", 100, 20), ("r2", "main", 200, 30), ("r3", "summary", None, 10)],
        )
    value = session_usage(sid, tmp_path, "call-A")
    assert value["input_tokens"] == 300 and value["output_tokens"] == 50
    assert value["calls"] == 2 and value["total_tokens"] == 350
    assert not value["complete"] and value["missing_usage_calls"] == 1
    assert session_usage(str(uuid.uuid4()), tmp_path, "call-B")["complete"] is False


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


@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
def test_custom_command_can_receive_prompt_on_stdin(tmp_path):
    script = tmp_path / "stdin_agent.py"
    script.write_text(
        "import sys; from pathlib import Path; p=sys.stdin.read(); assert 'DIAGNOSIS:' in p; "
        "Path('main.py').write_text('def solve():\\n    return 2\\n')"
    )
    store, parent, guard, scope = candidate(tmp_path)
    with store.edit(parent, guard) as view:
        AgenticMutator(agent=dict(backend="command", command=sys.executable, args=[str(script)], stdin=True)).optimize(
            view, DiagnosisReport(parent.snapshot_id, "fix"), context(scope, {})
        )
        assert b"return 2" in view.read_bytes("main.py")


def test_chunk_observer_preserves_tools_without_forwarding_role_or_premature_finish():
    events = [
        dict(choices=[dict(index=0, delta=dict(role="assistant"), finish_reason=None)]),
        dict(
            choices=[
                dict(
                    index=0,
                    delta=dict(
                        reasoning_content="think",
                        tool_calls=[
                            dict(
                                index=0,
                                id="call",
                                type="function",
                                function=dict(name="read_file", arguments="{"),
                            )
                        ],
                    ),
                    finish_reason=None,
                )
            ]
        ),
        dict(
            choices=[
                dict(
                    index=0,
                    delta=dict(tool_calls=[dict(index=0, function=dict(arguments="}"))]),
                    finish_reason="tool_calls",
                )
            ]
        ),
        dict(choices=[], usage=USAGE),
    ]
    raw = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events) + b"data: [DONE]\n\n"
    observed = []
    result = read_chat_stream(BytesIO(raw), 1, observe_chunk=observed.append)
    assert len(observed) == 2 and all("usage" not in chunk for chunk in observed)
    assert all(chunk["choices"][0]["finish_reason"] is None for chunk in observed)
    assert result["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] == "{}"
    assert result["usage"] == USAGE


def test_generic_worker_rejects_target_file_tools():
    with pytest.raises(ValueError, match="Worker"):
        AgentClient(container_image="example", backend="liteagent", enable_file_tools=True)


def test_format_messages_instruction_preserves_single_turn_and_marks_multi_turn_roles():
    single = format_messages_instruction(
        [
            dict(role="system", content="sys"),
            dict(role="user", content="ask"),
        ]
    )
    assert single == "sys\nask"

    multi = format_messages_instruction(
        [
            dict(role="system", content="sys"),
            dict(role="user", content="propose"),
            dict(role="assistant", content='{"name": "v1"}'),
            dict(role="user", content="reflect"),
        ]
    )
    assert multi == '### System\nsys\n\n### User\npropose\n\n### Assistant\n{"name": "v1"}\n\n### User\nreflect'

    with pytest.raises(ValueError, match="instruction"):
        format_messages_instruction(None)
    with pytest.raises(ValueError, match="string"):
        format_messages_instruction([dict(role="user", content=None)])
