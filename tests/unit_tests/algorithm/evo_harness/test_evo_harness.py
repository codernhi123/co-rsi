"""Unit tests for Evo-Harness configuration, skill storage, and curation parsers."""

import json
from io import StringIO
from types import SimpleNamespace

import pytest

from corsi.algorithm.evo_harness.config import normalize_config, prepare, validate_scope
from corsi.algorithm.evo_harness.shared import (
    apply_general_curation,
    apply_topic_curation,
    build_eval_feedback,
    compress_trajectory,
    extract_trajectory_signals,
    format_skill_markdown,
    parse_proposal,
    parse_skills,
    render_skill_tree,
    skill_path,
)
from corsi.application.experiment import load_experiment
from corsi.harness.liteagent.resources.runtime.workspace import skill_description
from corsi.substrate.configuration import ConfigurationError


def test_normalize_config_defaults_and_validation():
    cfg = normalize_config({})
    assert cfg["mode"] == "offline"
    assert cfg["batch_size"] == 16
    assert cfg["max_skills_per_topic"] == 5
    assert cfg["max_general_skills"] == 5
    assert cfg["feedback_level"] == "standard"
    assert cfg["skill_layout"] == "flat"
    assert cfg["seed"] is None

    with pytest.raises(ConfigurationError, match="mode"):
        normalize_config({"mode": "invalid"})
    with pytest.raises(ConfigurationError, match="feedback_level"):
        normalize_config({"feedback_level": "verbose"})
    with pytest.raises(ConfigurationError, match="skill_layout"):
        normalize_config({"skill_layout": "tree"})
    with pytest.raises(ConfigurationError, match="enable_topic_skills"):
        normalize_config({"enable_topic_skills": False, "enable_general_skills": False})
    with pytest.raises(ConfigurationError, match="batch_size"):
        normalize_config({"batch_size": 0})


def test_validate_scope_and_prepare():
    cfg = normalize_config({})
    validate_scope(cfg, {"editable": ["skills/**"], "readonly": []})

    with pytest.raises(ConfigurationError, match="scope"):
        validate_scope(cfg, {"editable": ["prompts/system.md"], "readonly": []})
    with pytest.raises(ConfigurationError, match="scope"):
        validate_scope(cfg, {"editable": ["skills/**"], "readonly": ["prompts/system.md"]})

    train_only = (SimpleNamespace(task_id="t1", split="train", public_input={"prompt": "q"}),)
    with pytest.raises(ValueError, match="Validation"):
        prepare({"mode": "offline"}, tasks=train_only)
    norm_online, _, _ = prepare({"mode": "online"}, tasks=train_only)
    assert norm_online["mode"] == "online"

    with pytest.raises(ValueError, match="Train"):
        prepare({"mode": "online"}, tasks=(SimpleNamespace(task_id="v1", split="val", public_input={"prompt": "q"}),))


def test_skill_paths_frontmatter_and_liteagent_compatibility():
    t_path, t_dir = skill_path("topic", "Order Cancel!", topic="Retail Policy", layout="flat")
    assert t_path == "skills/topic--retail-policy--order-cancel/SKILL.md"
    assert t_dir == "topic--retail-policy--order-cancel"
    t_md = format_skill_markdown(
        dir_name=t_dir,
        skill_name="order-cancel",
        description="Use when cancelling retail orders.",
        body="## Key techniques\n- Verify order status first.",
        level="topic",
        topic="retail-policy",
    )
    assert skill_description(StringIO(t_md), t_dir) == "Use when cancelling retail orders."

    g_path, g_dir = skill_path("general", "Verify Before Submit", layout="flat")
    assert g_path == "skills/general--verify-before-submit/SKILL.md"
    g_md = format_skill_markdown(
        dir_name=g_dir,
        skill_name="verify-before-submit",
        description="Use before final submission.",
        body="## Strategy\n- Re-check all constraints.",
        level="general",
    )
    assert skill_description(StringIO(g_md), g_dir) == "Use before final submission."

    records = parse_skills({t_path: t_md.encode("utf-8"), g_path: g_md.encode("utf-8")})
    assert [(r.level, r.topic, r.skill_name) for r in records] == [
        ("general", "", "verify-before-submit"),
        ("topic", "retail-policy", "order-cancel"),
    ]
    tree = render_skill_tree(records)
    assert "## general/" in tree and "## topic/retail-policy/" in tree

    nested_t, nested_dir = skill_path("topic", "order-cancel", topic="retail-policy", layout="nested")
    assert nested_t == "skills/topic/retail-policy/order-cancel/SKILL.md"
    assert nested_dir == "order-cancel"


def test_parse_proposal_variants():
    assert parse_proposal("ACTION: NONE\nNothing to add.", "task-1") is None
    assert parse_proposal("TOPIC: git\nACTION: NEW\nNAME: empty-body", "task-1") is None

    text = """\
ISSUE: Skipped verification
DETAIL: Did not re-read state
TOPIC: UI Settings
ACTION: NEW
NAME: Toggle Auto Label
DESCRIPTION: Use when updating auto label settings.
CONTENT:
## When to use
- Settings UI tasks
## Key techniques
- Toggle label off instead of deleting.
"""
    prop = parse_proposal(text, "task-10")
    assert prop is not None
    assert prop["topic"] == "ui-settings"
    assert prop["name"] == "toggle-auto-label"
    assert prop["action"] == "NEW"
    assert "Toggle label off" in prop["content"]

    enhance_text = "TOPIC: sql\nACTION: ENHANCE\nTARGET: join-rules\nDESCRIPTION: Better joins\nCONTENT:\n- Check NULLs"
    prop2 = parse_proposal(enhance_text, "task-11")
    assert prop2 is not None and prop2["name"] == "join-rules"


def test_topic_and_general_curation_respect_budgets():
    proposals = [
        {"name": "skill-a", "description": "desc A", "content": "- rule A"},
        {"name": "skill-b", "description": "desc B", "content": "- rule B"},
    ]
    decisions = """\
ACCEPT: skill-a
ACCEPT: skill-b
"""
    updated, stats = apply_topic_curation(decisions, proposals, {}, max_skills=1)
    assert list(updated.keys()) == ["skill-a"]
    assert stats == {"added": 1, "merged": 0, "skipped": 1}

    merge_text = """\
MERGE: skill-b INTO skill-a
NEW_CONTENT:
- rule A
- rule B
"""
    merged, mstats = apply_topic_curation(merge_text, proposals, updated, max_skills=1)
    assert "rule B" in merged["skill-a"]["body"]
    assert merged["skill-a"]["description"] == "desc A"
    assert mstats["merged"] == 1

    gen_text = """\
NEW_GENERAL: verify-state
DESCRIPTION: Verify state before finishing.
CONTENT:
- Check final state.

NEW_GENERAL: overflow-skill
DESCRIPTION: Should be blocked by budget.
CONTENT:
- Blocked.
"""
    gen_updated, gen_deleted, gstats = apply_general_curation(gen_text, {}, max_general=1)
    assert list(gen_updated.keys()) == ["verify-state"]
    assert not gen_deleted
    assert gstats == {"added": 1, "updated": 0, "deleted": 0}

    del_text = "DELETE_GENERAL: verify-state\nREASON: obsolete"
    gen_after, deleted, dstats = apply_general_curation(del_text, gen_updated, max_general=1)
    assert gen_after == {}
    assert deleted == {"verify-state"}
    assert dstats["deleted"] == 1

    # Word-boundary description truncation & trailing curator meta-note stripping
    noisy_gen = (
        "NEW_GENERAL: clean-output\n"
        "DESCRIPTION: " + "word " * 50 + "\n"
        "CONTENT:\n"
        "- Emit a single clean line.\n\n"
        "No deletions: existing skills remain load-bearing.\n"
    )
    cleaned, _, _ = apply_general_curation(noisy_gen, {}, max_general=2)
    assert cleaned["clean-output"]["description"].endswith("word")
    assert len(cleaned["clean-output"]["description"]) <= 200
    assert "No deletions" not in cleaned["clean-output"]["body"]


def test_trajectory_signals_compression_and_feedback_levels():
    trace = [
        {"kind": "model_call", "content": "Thinking..."},
        {"kind": "tool_call", "tool": "bash", "args": {"cmd": "pytest"}, "result": "Error: test failed"},
        {"kind": "tool_call", "tool": "bash", "args": {"cmd": "pytest"}, "result": "Error: timed out"},
        {"kind": "tool_call", "tool": "bash", "args": {"cmd": "pytest"}, "result": "Error: test failed"},
    ]
    signals = extract_trajectory_signals(trace)
    assert signals["n_turns"] == 1
    assert signals["n_tool_calls"] == 3
    assert signals["n_errors"] == 3
    assert signals["n_timeouts"] == 1
    assert signals["repeated_commands"] == ["pytest"]

    compressed = compress_trajectory(trace, "final answer", max_chars=500)
    assert "[Step 1]" in compressed and "[Final Output]" in compressed

    item = {"status": "graded", "scores": {"score": 0.0}, "public_feedback": {"detail": "wrong value"}}
    assert "Feedback details" not in build_eval_feedback(
        item, primary_metric="score", passed=False, feedback_level="minimal"
    )
    assert "Feedback details" in build_eval_feedback(
        item, primary_metric="score", passed=False, feedback_level="standard"
    )


def test_searchqa_evo_harness_example_loads_cleanly(tmp_path):
    import yaml

    path = tmp_path / "evo_harness.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "name": "liteagent-searchqa-evo-harness",
                "target": {"kind": "agent", "backend": "liteagent"},
                "scope": {"editable": ["skill"], "readonly": []},
                "orchestrator": {"preset": "evo_harness", "config": {"mode": "offline"}},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    experiment = load_experiment(path)
    config = experiment.get("config", experiment)
    assert config["orchestrator"]["use"] == "evo_harness"
    assert config["scope"]["editable"] == ["skill"]
    assert config["orchestrator"]["config"]["mode"] == "offline"


class _FakeWorkspace:
    def __init__(self, files: dict[str, bytes], parent_id: str = ""):
        self._files = dict(files)
        self.parent_id = parent_id

    def list_paths(self):
        return sorted(self._files)

    def read_bytes(self, path: str) -> bytes:
        return self._files[path]

    def write_bytes(self, path: str, content: bytes) -> None:
        self._files[path] = bytes(content)

    def delete(self, path: str) -> None:
        self._files.pop(path, None)

    def access(self, path: str) -> str:
        return "editable" if path.startswith("skills/") else "readonly"


class _FakeModel:
    def __init__(self, replies_fn):
        self.replies_fn = replies_fn
        self.calls = []

    async def invoke(self, *, messages, **kwargs):
        self.calls.append(messages)
        return SimpleNamespace(content=self.replies_fn(messages), finish_reason="stop")


class _FakeRuntime:
    def __init__(self, *, root_files, tasks, model, fail_at_checkpoint=None, max_attempts=None):
        self.config = {"primary_metric": "score"}
        self.tasks = tasks
        self.snapshots = {"snap-0": dict(root_files)}
        self.records = {}
        self.rounds_committed = {}
        self.eval_reports = {}
        self.eval_calls = []
        self.attempts = {}
        self.current_version = "snap-0"
        self.fail_at_checkpoint = fail_at_checkpoint
        self.max_attempts = max_attempts
        self._counter = 0

        from corsi.algorithm.evo_harness.operators.diagnose.evo_harness_reflection import EvoHarnessReflector
        from corsi.algorithm.evo_harness.operators.optimize.evo_harness_curator import EvoHarnessCurator

        self.model = model
        self._operators = {
            "diagnose": EvoHarnessReflector(),
            "optimize": EvoHarnessCurator(),
            "filter": SimpleNamespace(check=lambda **kw: SimpleNamespace(accepted=True, reason="ok")),
        }
        self.state = SimpleNamespace(diff=lambda cand, *, against: SimpleNamespace(files=()))

    def operator_spec(self, slot):
        return self._operators[slot]

    def view(self, snapshot_id):
        return SimpleNamespace(snapshot_id=snapshot_id, files=self.snapshots[snapshot_id])

    def stop_reason(self):
        return None

    def started(self, attempt):
        return attempt in self.attempts

    def start(self, attempt, *, parent):
        self.attempts[attempt] = {"parent": parent, "status": "started"}

    def finish_attempt(self, attempt, status, reason, *, parent, candidate=None):
        self.attempts[attempt].update(status=status, reason=reason, candidate=candidate)

    def fail(self, attempt, reason):
        self.attempts[attempt].update(status="failed", reason=reason)

    def load_record(self, key):
        return self.records.get(key)

    def record(self, key, value):
        self.records[key] = value

    def import_round(self, name):
        if name not in self.rounds_committed:
            return 0, None
        step, state = self.rounds_committed[name]
        return step + 1, dict(state)

    def rounds(self, name, start, *, limit):
        return range(start, limit)

    def commit_round(self, name, step, state, snapshots):
        self.rounds_committed[name] = (step, dict(state))

    def checkpoint(self, label):
        if self.fail_at_checkpoint == label:
            self.fail_at_checkpoint = None
            raise InterruptedError(label)

    def version_state(self):
        return {"current_version": self.current_version}

    def evaluation_report(self, eval_id):
        return self.eval_reports[eval_id]

    def evaluate(self, eval_id, snapshot_id, split, attempt=None, task_ids=None):
        if eval_id in self.eval_reports:
            return self.eval_reports[eval_id]
        self.eval_calls.append((eval_id, snapshot_id, split, task_ids))
        files = self.snapshots[snapshot_id]
        has_topic = any(p.startswith("skills/topic--") for p in files)
        has_general = any(p.startswith("skills/general--") for p in files)
        score = 1.0 if (has_topic and has_general) else (0.6 if (has_topic or has_general) else 0.0)
        selected = (
            [t for t in self.tasks if t.split == split and (task_ids is None or t.task_id in task_ids)]
        )
        items = [
            {
                "task_id": t.task_id,
                "status": "graded",
                "scores": {"score": score},
                "output": f"ans-{t.task_id}",
                "public_feedback": {"detail": "missed final check"} if score == 0.0 else {"detail": "ok"},
                "calls": [],
                "trace": [{"kind": "tool_call", "tool": "search", "args": {"q": t.task_id}, "result": "ok"}],
            }
            for t in selected
        ]
        report = {
            "evaluation_id": eval_id,
            "snapshot_id": snapshot_id,
            "split": split,
            "complete": True,
            "metrics": {"score": score},
            "conditions": {"metrics": {"score": {"direction": "maximize"}}},
            "items": items,
        }
        self.eval_reports[eval_id] = report
        return report

    def context(self, attempt, *, baseline=None):
        del baseline
        from dataclasses import dataclass

        @dataclass
        class _FakeContext:
            call_id: str
            config: dict
            inputs: dict
            llm: object
            record: object

        artifacts = {}
        return _FakeContext(
            call_id=attempt,
            config={"primary_metric": "score"},
            inputs={},
            llm=self.model,
            record=lambda name, value: artifacts.__setitem__(name, value),
        )

    def compute(self, key, operator, *, request, target_snapshot_id=None, slot=None, role=None, config_override=None):
        del target_snapshot_id, slot
        if key in self.records:
            return self.records[key]
        ctx = self.context(key.split(":", 1)[0])
        if config_override:
            ctx.config.update(config_override)
        if role == "diagnose":
            res = operator.run(request, ctx)
        elif role == "filter":
            res = operator.check(
                parent=request.parent,
                candidate=request.candidate,
                diff=request.diff,
                rollout=request.rollout,
                ctx=ctx,
            )
        else:
            raise AssertionError(f"Unexpected compute call: {key} ({role})")
        self.records[key] = res
        return res

    def edit(
        self,
        key,
        base_snapshot,
        editor,
        *,
        request,
        origin_parent_id=None,
        slot="optimize",
        config_override=None,
    ):
        del origin_parent_id, slot
        from corsi.contracts.models import EditReceipt

        if key in self.records:
            sid = self.records[key]
            return SimpleNamespace(snapshot_id=sid), EditReceipt(summary="")
        ctx = self.context(key.split(":", 1)[0])
        if config_override:
            ctx.config.update(config_override)
        ws = _FakeWorkspace(self.snapshots[base_snapshot], parent_id=base_snapshot)
        before = dict(ws._files)
        receipt = editor.edit(ws, request, ctx)
        if ws._files == before:
            sid = base_snapshot
        else:
            self._counter += 1
            sid = f"snap-{self._counter}"
            self.snapshots[sid] = dict(ws._files)
        self.records[key] = sid
        return SimpleNamespace(snapshot_id=sid), receipt

    def record_candidate(self, attempt, parent, mutation, rollout):
        self.attempts[attempt]["candidate"] = mutation["snapshot_id"]

    def retain_update(self, attempt, parent, candidate, reason):
        self.attempts[attempt].update(status="accepted", candidate=candidate, reason=reason)

    def activate(self, candidate, *, key):
        self.current_version = candidate

    def promote(self, selected, *, key):
        self.records[key] = selected

    def finish_selected(self, reason, versions, selected, selected_evaluation=None, **extra):
        return {
            "reason": reason,
            "versions": versions,
            "selected_version": selected,
            "selected_evaluation": selected_evaluation,
            **extra,
        }


def _canned_evo_reply(messages):
    sys_text = messages[0]["content"]
    user_text = messages[1]["content"]
    if "Step 2: Propose a GENERALIZABLE skill" in user_text:
        return (
            "ISSUE: Missed verification\n"
            "DETAIL: Did not check final state\n"
            "TOPIC: verification\n"
            "ACTION: NEW\n"
            "NAME: check-final-state\n"
            "DESCRIPTION: Verify final state before finishing.\n"
            "CONTENT:\n"
            "- Always verify final state.\n"
        )
    if "You are a skill curator for a task-solving agent" in sys_text:
        return "ACCEPT: check-final-state"
    if "You are a meta-learning curator" in sys_text:
        return (
            "NEW_GENERAL: verify-before-submit\n"
            "DESCRIPTION: Re-check all constraints before submitting.\n"
            "CONTENT:\n"
            "- Re-read task constraints before final answer.\n"
        )
    return "ACTION: NONE"


def test_orchestrator_offline_online_ablations_and_resume():
    from corsi.algorithm.evo_harness.orchestrator import EvoHarnessOrchestrator

    root_files = {"skills/seed-guide/SKILL.md": b"---\nname: seed-guide\ndescription: Seed.\n---\n\n- Seed.\n"}
    tasks = (
        SimpleNamespace(task_id="tr-1", split="train", public_input={"prompt": "q1"}),
        SimpleNamespace(task_id="tr-2", split="train", public_input={"prompt": "q2"}),
        SimpleNamespace(task_id="tr-3", split="train", public_input={"prompt": "q3"}),
        SimpleNamespace(task_id="tr-4", split="train", public_input={"prompt": "q4"}),
        SimpleNamespace(task_id="va-1", split="val", public_input={"prompt": "vq1"}),
        SimpleNamespace(task_id="te-1", split="test", public_input={"prompt": "SECRET_TEST_PROMPT"}),
    )

    # 1. Offline mode with mid-run interruption and resume reusing committed calls
    model = _FakeModel(_canned_evo_reply)
    rt = _FakeRuntime(root_files=root_files, tasks=tasks, model=model, fail_at_checkpoint="evo_harness:activated")
    cfg = normalize_config({"mode": "offline", "batch_size": 2, "shuffle": False, "write_skill_tree": True})
    ctx = SimpleNamespace(runtime=rt, config=cfg, root="snap-0")

    with pytest.raises(InterruptedError, match="evo_harness:activated"):
        EvoHarnessOrchestrator.run(ctx)
    calls_before = len(model.calls)
    assert calls_before == 4  # 2 fail reflections + 1 topic curator + 1 general curator

    result = EvoHarnessOrchestrator.run(ctx)
    assert result["reason"] == "stream_finished"
    assert result["selected_version"] == "snap-1"
    assert len(model.calls) == calls_before  # batch 0 reused; batch 1 passed so 0 new worker calls
    final_files = rt.snapshots[result["selected_version"]]
    assert "skills/topic--verification--check-final-state/SKILL.md" in final_files
    assert "skills/general--verify-before-submit/SKILL.md" in final_files
    assert "skills/SKILL_TREE.md" in final_files
    # Test task never leaked to worker
    assert all("SECRET_TEST_PROMPT" not in json.dumps(call) for call in model.calls)

    # 2. Online mode (no val required, tracks online_score)
    model_online = _FakeModel(_canned_evo_reply)
    rt_online = _FakeRuntime(root_files=root_files, tasks=tasks[:4], model=model_online)
    cfg_online = normalize_config({"mode": "online", "batch_size": 2, "shuffle": False})
    res_online = EvoHarnessOrchestrator.run(SimpleNamespace(runtime=rt_online, config=cfg_online, root="snap-0"))
    assert res_online["evo_harness_mode"] == "online"
    assert res_online["online_tasks"] == 4
    assert res_online["online_score"] == pytest.approx(0.5)
    assert all(call[2] == "train" for call in rt_online.eval_calls)

    # 3. No Propose ablation (do_propose=False -> general skills only)
    model_np = _FakeModel(_canned_evo_reply)
    rt_np = _FakeRuntime(root_files=root_files, tasks=tasks, model=model_np, max_attempts=1)
    cfg_np = normalize_config({"mode": "offline", "batch_size": 2, "shuffle": False, "do_propose": False})
    res_np = EvoHarnessOrchestrator.run(SimpleNamespace(runtime=rt_np, config=cfg_np, root="snap-0"))
    np_files = rt_np.snapshots[res_np["selected_version"]]
    assert "skills/general--verify-before-submit/SKILL.md" in np_files
    assert not any(p.startswith("skills/topic--") for p in np_files)


def test_evo_harness_curator_generic_edit_task_fallback():
    from corsi.algorithm.evo_harness.operators.optimize.evo_harness_curator import EvoHarnessCurator
    from corsi.contracts.models import EditTask, OperatorContext

    path = "skills/seed-guide/SKILL.md"
    ws = _FakeWorkspace({path: b"old\n"}, parent_id="snap-0")
    model = _FakeModel(
        lambda _msgs: json.dumps({"operations": [{"op": "write", "path": path, "content": "new\n"}]})
    )
    ctx = OperatorContext(call_id="generic", config={}, llm=model, record=lambda *_: None)
    EvoHarnessCurator().edit(
        ws, EditTask(focus_paths=(path,), instruction="Update seed guide skill"), ctx
    )
    assert ws.read_bytes(path) == b"new\n"
    assert len(model.calls) == 1

