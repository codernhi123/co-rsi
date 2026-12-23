# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Actual CLI subprocess delivery and Scope enforcement, without paid model calls."""

import json
import os
from dataclasses import replace

import pytest

from corsi.adapters.worker.agentic.cli import completion
from corsi.contracts.models import DiagnosisReport
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator
from tests.unit_tests.adapters.worker.candidate_workspace import candidate, config, context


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
 if 'LIVE EVOLUTION INDEX' in prompt:
  index=Path(re.search(r'LIVE EVOLUTION INDEX \\(public coordination data\\): (.+)',prompt)[1])
  assert ['--trusted-dir',str(index.parent)] in [args[i:i+2] for i in range(len(args)-1)]
  assert 'attempts' in json.loads(index.read_text())
  note=Path(re.search(r'short JSON note to (.+) with one field:',prompt)[1])
  note.write_text(json.dumps({'implementation':'Replace the example solver; preserve read-only input.'}))
 (Path.cwd()/'memory.db').write_text('Runtime metadata, not source delivery')
 if 'SHARED WORKSPACE' in prompt:
  shared=Path(re.search(r'SHARED WORKSPACE \\(read-only frozen references and branch publications\\): (.+)',prompt)[1])
  assert ['--trusted-dir',str(shared)] in [args[i:i+2] for i in range(len(args)-1)]
  assert (shared/'references/docs/guide.txt').read_text()=='public reference'
  outbox=Path(re.search(r'Publish reusable files or notes by writing them under (.+)\\. Only a successful',prompt)[1])
  (outbox/'finding.txt').write_text('reusable implementation note')
elif backend=='pi':
 prompt=Path(re.match(r'Read (.+) and complete',args[-1])[1]).read_text(); workspace=Path.cwd()
else:
 prompt=Path(args[0]).read_text(); workspace=Path(args[1])
assert 'DIAGNOSIS:' in prompt and 'ATTEMPT HISTORY:' in prompt
scratch=Path(os.environ['TMPDIR'])
assert scratch.is_dir() and scratch==workspace.parent/'state/tmp'
assert os.environ['CORSI_AGENT_TMP']==str(scratch)
assert str(scratch) in prompt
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


def test_invalid_configuration_is_rejected():
    value = dict(agent=dict(args=["--api-key=secret"]))
    with pytest.raises(ValueError):
        AgenticMutator(**value)


@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
def test_all_protocols_deliver_add_delete_and_receive_history(tmp_path, script, monkeypatch):
    backend = "workswarm"
    monkeypatch.setenv("CORSI_CANNBENCH_PASSWORD", "not-for-agent")
    monkeypatch.setenv("EXTRA_TEST_TOKEN", "sensitive-test-value")
    store, parent, guard, scope = candidate(tmp_path)
    records = {}
    with store.edit(parent, guard) as view:
        AgenticMutator(**config(script, backend, objective="User-defined objective")).optimize(
            view,
            DiagnosisReport(parent.snapshot_id, "Improve the source using public feedback"),
            context(scope, records),
        )
        assert b"return 2" in view.read_bytes("main.py")
        assert view.read_bytes("new.py") == b"# new source\n" and "old.py" not in view.list_paths()
        assert view.read_bytes("reference.txt") == b"read-only"
    prompt = records.get("agentic-input", {}).get("prompt", "")
    assert "User-defined objective" in prompt
    assert "Previous mechanism failed" in prompt
    assert "sensitive-test-value" not in json.dumps(records)
    assert records.get("agentic-usage", {}).get("complete") is False


@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
def test_task_file_includes_only_available_context(tmp_path, script):
    with_service = True
    store, parent, guard, scope = candidate(tmp_path)
    records = {}
    task = tmp_path / "TASK.md"

    class ProbeService:
        @staticmethod
        def instructions():
            return "Use the fixture probe only when needed."

        def __call__(self, directory):
            pass

    class CapturingMutator(AgenticMutator):
        def session_service(self, workspace, state, candidate_view, ctx):
            return ProbeService() if with_service else None

        def prepare_session(self, workspace, state, prompt_file, ctx):
            task.write_bytes(prompt_file.read_bytes())

    ctx = context(scope, records)
    index = tmp_path / "evolution-summary.json"
    index.write_text('{"attempts": []}')
    ctx = replace(ctx, inputs=dict(evolution_tree=dict(path=str(index))))
    if not with_service:
        ctx = replace(ctx, experiences=())
    with store.edit(parent, guard) as view:
        CapturingMutator(**config(script)).optimize(
            view,
            DiagnosisReport(parent.snapshot_id, "Use public Train evidence"),
            ctx,
        )
        assert b"return 2" in view.read_bytes("main.py")
    prompt = task.read_text()
    assert prompt == records["agentic-input"]["prompt"]
    assert all(f"## {name}" in prompt for name in ("Platform delivery rules", "Workspace and scope", "Evidence"))
    assert "Use public Train evidence" in prompt
    assert "LIVE EVOLUTION INDEX" in prompt
    assert str(index) in prompt
    assert "Direction:" in prompt
    assert ("## Platform services" in prompt) is with_service
    assert ("Use the fixture probe only when needed" in prompt) is with_service
    assert ("Previous mechanism failed" in prompt) is with_service


@pytest.mark.skipif(
    os.name != "posix" or getattr(os, "getuid", lambda: -1)() != 0,
    reason="External UID policy requires a root supervisor",
)
def test_external_uid_policy_is_supervisor_owned_before_cli_launch(tmp_path, script):
    store, parent, guard, scope = candidate(tmp_path)
    seen = []

    class CapturingMutator(AgenticMutator):
        workspace_uid = 10001

        def prepare_session(self, workspace, state, prompt_file, ctx):
            policy = workspace.parent / "workspace-access.json"
            seen.append(json.loads(policy.read_text()))
            assert policy.stat().st_uid == 0
            assert policy.stat().st_mode & 0o222 == 0

    with store.edit(parent, guard) as view:
        CapturingMutator(**config(script)).optimize(
            view, DiagnosisReport(parent.snapshot_id, "Use the external UID Worker"), context(scope, {})
        )
    assert seen[0]["reference.txt"] == "readonly"
    assert seen[0]["main.py"] == "editable"


@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
def test_invalid_delivery_never_partially_imports(tmp_path, script):
    mode = "readonly"
    store, parent, guard, scope = candidate(tmp_path)
    with store.edit(parent, guard) as view:
        with pytest.raises(InvalidOperatorOutput):
            AgenticMutator(**config(script, mode=mode)).optimize(
                view, DiagnosisReport(parent.snapshot_id, "fix"), context(scope, {})
            )
        assert view.read_bytes("main.py") == parent.files["main.py"].content
        assert view.read_bytes("old.py") == b"old"


@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
def test_workswarm_can_read_public_live_index_via_explicit_trusted_directory(tmp_path, script):
    store, parent, guard, scope = candidate(tmp_path)
    public = tmp_path / "public"
    public.mkdir()
    index = public / "evolution-summary.json"
    index.write_text('{"attempts": []}')
    records = {}
    ctx = replace(context(scope, records), inputs=dict(evolution_tree=dict(path=str(index))))
    with store.edit(parent, guard) as view:
        AgenticMutator(**config(script, "workswarm")).optimize(
            view, DiagnosisReport(parent.snapshot_id, "Coordinate with pending attempts"), ctx
        )
    argv = records["agentic-input"]["argv"]
    assert ["--trusted-dir", str(public)] in [argv[i : i + 2] for i in range(len(argv) - 1)]
    assert str(index) in records["agentic-input"]["prompt"]
    assert records["agentic-coordination"]["implementation"].startswith("Replace the example solver")


@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
def test_native_shared_workspace_and_publication_stay_outside_candidate(tmp_path, script):
    import base64

    from corsi.orchestration.workspaces import materialize, normalize_workspace

    store, parent, guard, scope = candidate(tmp_path)
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "guide.txt").write_text("public reference")
    policy = normalize_workspace(dict(references=dict(docs=str(docs)), contributions=True))
    shared = materialize("native-sharing-test", "attempt-0", "optimize", policy, {})
    records = {}
    ctx = replace(context(scope, records), inputs=dict(workspace=shared))
    with store.edit(parent, guard) as view:
        AgenticMutator(**config(script, "workswarm")).optimize(
            view, DiagnosisReport(parent.snapshot_id, "Use shared references"), ctx
        )
        assert all("finding.txt" not in p and "guide.txt" not in p for p in view.list_paths())
    files = records["workspace-contribution"]["files"]
    assert base64.b64decode(files["finding.txt"]) == b"reusable implementation note"


@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
def test_failed_delivery_cleans_staging_before_retry(tmp_path, script):
    store, parent, guard, scope = candidate(tmp_path)
    staged = []

    class CapturingMutator(AgenticMutator):
        def prepare_session(self, workspace, state, prompt_file, ctx):
            assert prompt_file.is_file()
            staged.append((workspace, state, prompt_file))

    diagnosis = DiagnosisReport(parent.snapshot_id, "fix")
    failed_records, retry_records = {}, {}
    with store.edit(parent, guard) as view:
        with pytest.raises(InvalidOperatorOutput, match="Agent reported failed delivery"):
            CapturingMutator(**config(script, mode="exit")).optimize(view, diagnosis, context(scope, failed_records))
        assert not any(path.exists() for path in staged[0])
        assert view.read_bytes("main.py") == parent.files["main.py"].content
        assert view.read_bytes("old.py") == b"old"

        CapturingMutator(**config(script)).optimize(view, diagnosis, context(scope, retry_records))
        assert b"return 2" in view.read_bytes("main.py")

    assert staged[1] != staged[0]
    assert not any(path.exists() for path in staged[1])
    assert failed_records["agentic-input"]["session_id"] != retry_records["agentic-input"]["session_id"]
    assert retry_records["agentic-usage"]["parent_snapshot"] == parent.snapshot_id


@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
def test_unchanged_delivery_does_not_create_diff(tmp_path, script):
    store, parent, guard, scope = candidate(tmp_path)
    with store.edit(parent, guard) as view:
        AgenticMutator(**config(script, mode="unchanged")).optimize(
            view, DiagnosisReport(parent.snapshot_id, "fix"), context(scope, {})
        )
        assert store.create_candidate(parent, view).snapshot is None


def test_zero_exit_cannot_hide_protocol_failure():
    assert not completion("codex", 0, '{"type":"error"}\n')


def test_large_evidence_uses_readable_lossless_sidecar_outside_product(tmp_path):
    from corsi.orchestration.operator.optimize.agentic_mutator import evidence_reference

    evidence = "公共反馈及完整路径\n" * 60000
    state = tmp_path / "state"
    state.mkdir()
    reference = evidence_reference(state, "stage-inputs", evidence)
    path = state / "evidence-stage-inputs.txt"
    assert len(reference) < 400
    assert str(path) in reference
    assert path.read_text(encoding="utf-8") == evidence
    assert evidence_reference(state, "small", "DIAGNOSIS: precise direction") == "DIAGNOSIS: precise direction"
    assert not (state / "evidence-small.txt").exists()


@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
def test_large_stage_evidence_does_not_flood_managed_agent_prompt(tmp_path, script):
    store, parent, guard, scope = candidate(tmp_path)
    records, captured = {}, {}
    large = "public measurement " * 40000

    class CapturingMutator(AgenticMutator):
        def prepare_session(self, workspace, state, prompt_file, ctx):
            captured["prompt"] = prompt_file.read_text()
            captured["evidence"] = (state / "evidence-stage-inputs.txt").read_text()

    ctx = replace(context(scope, records), inputs={"public_feedback": large})
    with store.edit(parent, guard) as view:
        diagnosis = DiagnosisReport(parent.snapshot_id, "Implement direction")
        CapturingMutator(**config(script)).optimize(view, diagnosis, ctx)
        assert b"return 2" in view.read_bytes("main.py")
    assert len(captured["prompt"]) < 20000
    assert large in captured["evidence"]
    assert "evidence-stage-inputs.txt" in captured["prompt"]


@pytest.mark.parametrize("verified", [True, False])
@pytest.mark.parametrize("termination", ["timeout", "failed"])
@pytest.mark.skipif(os.name != "posix", reason="Workspace imports require POSIX")
def test_platform_delivery_keeps_one_source_after_confirmed_timeout(
    tmp_path, script, monkeypatch, verified, termination
):
    import corsi.orchestration.operator.optimize.agentic_mutator as module

    store, parent, guard, scope = candidate(tmp_path)
    records = {}

    def execute(config, execution, ctx, **kwargs):
        service = kwargs["service"]
        workspace = execution.workspace
        (workspace / "main.py").write_text("def solve(): return 3\n")
        if verified:
            from corsi.adapters.worker.agentic.workspace import scan_live

            j = service.attempt_journal
            e = j.begin(scan_live(workspace, config["max_product_bytes"]), "full-suite")
            j.finish(e, dict(build_status="passed", correctness_status="passed", complete=True, operator_matches=True))
        (workspace / "main.py").write_text("def solve(): return 999\n")
        log = execution.state / "agent.log"
        log.write_text("no final report")
        return dict(
            status="failed",
            reason=termination,
            fatal=False,
            cancelled=False,
            execution=dict(ended_at=2, returncode=-9, termination_reason=termination),
        ), log

    class Service:
        def instructions(self):
            return "Optional probe only."

        def validate_delivery(self, files):
            pytest.fail("Platform mode must not require a pre-delivery receipt")

    class Mutator(AgenticMutator):
        def session_service(self, *a):
            return Service()

    monkeypatch.setattr(module, "execute", execute)
    with store.edit(parent, guard) as view:
        Mutator(**config(script, delivery_policy="platform")).optimize(
            view, DiagnosisReport(parent.snapshot_id, "direction"), context(scope, records)
        )
        assert str(3 if verified else 999).encode() in view.read_bytes("main.py")
    assert records["platform-delivery"]["source"] == ("verified-checkpoint" if verified else "final-workspace")
    assert records["platform-delivery"]["validation"] == "pending-independent-evaluation"
    assert len([k for k in records if k == "platform-delivery"]) == 1


@pytest.mark.parametrize(
    "change",
    [
        dict(cancelled=True),
        dict(fatal=True),
        dict(execution=dict(ended_at=None, returncode=None, termination_reason="unknown")),
    ],
)
@pytest.mark.skipif(os.name != "posix", reason="Workspace imports require POSIX")
def test_platform_delivery_does_not_import_cancelled_or_uncertain_execution(tmp_path, script, monkeypatch, change):
    import corsi.orchestration.operator.optimize.agentic_mutator as module

    store, parent, guard, scope = candidate(tmp_path)
    records = {}

    def execute(config, execution, ctx, **kwargs):
        (execution.workspace / "main.py").write_text("modified")
        log = execution.state / "agent.log"
        log.write_text("")
        return dict(
            dict(
                status="failed",
                reason="timeout",
                cancelled=False,
                fatal=False,
                execution=dict(ended_at=2, returncode=-9, termination_reason="timeout"),
            ),
            **change,
        ), log

    monkeypatch.setattr(module, "execute", execute)
    with store.edit(parent, guard) as view:
        with pytest.raises(InvalidOperatorOutput):
            AgenticMutator(**config(script, delivery_policy="platform")).optimize(
                view, DiagnosisReport(parent.snapshot_id, "direction"), context(scope, records)
            )
        assert b"return 1" in view.read_bytes("main.py")
    assert "platform-delivery" not in records


@pytest.mark.skipif(os.name != "posix", reason="Workspace imports require POSIX")
def test_platform_diagnosis_timeout_builds_factual_handoff_without_a_report(tmp_path, script, monkeypatch):
    import corsi.orchestration.operator.optimize.agentic_mutator as module
    from corsi.contracts.models import ScopeView
    from corsi.orchestration.operator.diagnose.agentic_diagnoser import AgenticDiagnoser

    _, snapshot, _, scope = candidate(tmp_path)
    records = {}
    parent = ScopeView(snapshot.snapshot_id, {"main.py": snapshot.files["main.py"].content})

    def execute(config, execution, ctx, **kwargs):
        log = execution.state / "agent.log"
        log.write_text("No report before timeout")
        return dict(
            status="failed",
            reason="timeout",
            fatal=False,
            cancelled=False,
            execution=dict(ended_at=2, returncode=-9, termination_reason="timeout"),
        ), log

    monkeypatch.setattr(module, "execute", execute)
    diagnosis = AgenticDiagnoser(**config(script, delivery_policy="platform")).diagnose(
        parent, dict(split="train", snapshot_id=parent.snapshot_id), context(scope, records)
    )
    assert "Platform factual handoff" in diagnosis.summary
    assert "no Agent diagnosis narrative" in diagnosis.summary
    assert records["attempt-index"]["termination"] == "timeout"
    assert parent.files["main.py"] == snapshot.files["main.py"].content


@pytest.mark.skipif(os.name != "posix", reason="Native checkpoint socket requires POSIX")
def test_optional_checkpoint_discovery_cannot_block_early_exit_recovery(tmp_path):
    from corsi.adapters.worker.agentic.attempts import AttemptJournal

    store, parent, guard, scope = candidate(tmp_path)
    records = {}
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    with store.edit(parent, guard) as view:
        before = {p: view.read_bytes(p) for p in view.list_paths()}
        journal = AttemptJournal(view, before, tmp_path / "checkpoints", records.__setitem__, "early-exit")
        worker = AgenticMutator(delivery_policy="platform", agent=dict(backend="workswarm"))
        with worker.tool_endpoint(workspace, state, view, context(scope, records), journal=journal):
            pass  # The Agent stopped before discovering optional tools.
