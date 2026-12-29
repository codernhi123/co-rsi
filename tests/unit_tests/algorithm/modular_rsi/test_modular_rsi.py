# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for ModularRSI configuration, state machines, operators, and Experiment binding."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest
import yaml

from corsi.algorithm.modular_rsi.config import normalize_config, prepare, validate_loop
from corsi.algorithm.modular_rsi.operators.diagnose._common import (
    parse_finding_json,
    parse_review_verdict,
)
from corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_diagnoser import ModularRSIContrastDiagnoser
from corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_integration_analyzer import (
    ModularRSIIntegrationAnalyzer,
)
from corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_merge_analyzer import (
    ModularRSIMergeAnalyzer,
)
from corsi.algorithm.modular_rsi.operators.optimize.modular_rsi_editor import ModularRSIEditor
from corsi.algorithm.modular_rsi.state import (
    BUCKET_ALL_PASS_EFFICIENT,
    BUCKET_ALL_PASS_WASTEFUL,
    BUCKET_FIXABLE_FAIL,
    BUCKET_INFRA_ONLY,
    BUCKET_MIXED,
    BUCKET_STUCK_FAIL,
    CHANGE_LOCAL_GATES,
    LANE_INCUMBENT,
    LANE_NOVELTY,
    LANE_OUT_OF_SCOPE,
    PARSE_FAILED,
    PARSE_OK,
    PARSE_SALVAGED,
    STATE_ATTEMPTED,
    STATE_PROMOTED,
    STATE_REJECTED_IMPLEMENTATION,
    STATE_SELECTED,
    STATE_TABOO,
    TREE_WIDE_GATES,
    EvolutionHistory,
    FindingRecord,
    ProposalBacklog,
    ReviewHealth,
    RolloutObservation,
    RouterLedger,
    RoutingDecision,
    TrajectoryMemory,
    check_action_gate,
    compute_disjoint_rebase,
    evaluate_paired_regression,
    extract_observations_from_report,
    is_execution_code_break,
    is_passing,
    is_real_failure,
    plan_lane_promotion_order,
    route_batch,
    run_program_check,
    validate_routing_payload,
)
from corsi.application.evolution import compile_policy
from corsi.application.experiment import load_experiment
from corsi.application.native_methods import METHOD_FLOWS, NORMAL_ENDINGS, completed, configure, method_recipe
from corsi.application.recipe.policy import normalize_scope
from corsi.contracts.models import DiagnosisReport, OperatorContext, ScopeSpec, ScopeView
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, ScopeViolation, SnapshotStore
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


def test_config_defaults_and_validation():
    cfg = normalize_config({})
    assert cfg["epochs"] == 3
    assert cfg["batch_size"] == 10
    assert cfg["k_rollouts"] == 3
    assert cfg["max_lanes"] == 2
    assert cfg["enable_cross_module_integration"] is True
    assert cfg["enable_diff_review"] is True
    assert cfg["enable_program_check"] is True
    assert cfg["enable_execution_validation"] is True

    with pytest.raises(ValueError, match="max_lanes"):
        normalize_config({"max_lanes": 3})
    with pytest.raises(ValueError, match="locked_module"):
        normalize_config({"locked_module": "unknown", "modules": {"tools": ["tools/shell.py"]}})
    with pytest.raises(ValueError, match="wasteful_repeat_ratio"):
        normalize_config({"wasteful_repeat_ratio": 1.5})
    with pytest.raises(ValueError, match="boolean"):
        normalize_config({"enable_diff_review": "yes"})


def test_validate_loop_enforces_scheduling_quotas():
    cfg_two = normalize_config({"max_lanes": 2})
    with pytest.raises(ValueError, match="loop.scheduling"):
        validate_loop(cfg_two, {"scheduling": {"quotas": {"search": {"frontier": 1}, "compute": {"slots": 2}}}})
    with pytest.raises(ValueError, match="loop.scheduling"):
        validate_loop(cfg_two, {"scheduling": {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 1}}}})
    validate_loop(cfg_two, {"scheduling": {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 2}}}})

    cfg_one = normalize_config({"max_lanes": 1})
    validate_loop(cfg_one, {"scheduling": {"quotas": {"search": {"frontier": 1}, "compute": {"slots": 1}}}})


def test_prepare_checks_train_and_val_splits():
    cfg = normalize_config({"validate_on_val": True})
    train_only = [SimpleNamespace(split="train", task_id="t1")]
    with pytest.raises(ValueError, match="Validation"):
        prepare(cfg, operators={}, tasks=train_only)
    with pytest.raises(ValueError, match="Train"):
        prepare(cfg, operators={}, tasks=[SimpleNamespace(split="val", task_id="v1")])

    no_val_cfg = normalize_config({"validate_on_val": False})
    prepared_cfg, identity, per_task = prepare(no_val_cfg, operators={}, tasks=train_only)
    assert prepared_cfg["validate_on_val"] is False
    assert identity["search"]["validate_on_val"] is False
    assert per_task is True


def test_router_buckets_trajectory_memory_and_cooldown_renewal():
    ledger = RouterLedger()
    memory = TrajectoryMemory()
    memory.record(
        [RolloutObservation("t_mem", 0, "snap0", 1.0, "graded", n_episodes=5, output_excerpt="ok")],
        pass_threshold=1.0,
    )

    obs = [
        # all_pass_efficient
        RolloutObservation("t_eff", 0, "s1", 1.0, "graded", n_episodes=4, repeated_action_ratio=0.0),
        RolloutObservation("t_eff", 1, "s1", 1.0, "graded", n_episodes=6, repeated_action_ratio=0.1),
        # all_pass_wasteful
        RolloutObservation("t_waste", 0, "s1", 1.0, "graded", n_episodes=40, repeated_action_ratio=0.2),
        RolloutObservation("t_waste", 1, "s1", 1.0, "graded", n_episodes=35, repeated_action_ratio=0.6),
        # mixed
        RolloutObservation("t_mix", 0, "s1", 1.0, "graded", n_episodes=8),
        RolloutObservation("t_mix", 1, "s1", 0.0, "graded", n_episodes=12),
        # fixable_fail with historical pass in TrajectoryMemory
        RolloutObservation("t_mem", 0, "s1", 0.0, "graded", n_episodes=10),
        # infra_only (excluded)
        RolloutObservation("t_infra", 0, "s1", None, "failed", error_reason="RateLimitException"),
    ]
    routed = route_batch(
        obs,
        ledger=ledger,
        memory=memory,
        epoch=0,
        pass_threshold=1.0,
        wasteful_episodes=30,
        wasteful_repeat_ratio=0.5,
        stuck_n=2,
        cooldown_m=2,
        enable_efficiency=True,
    )
    assert routed.buckets[BUCKET_ALL_PASS_EFFICIENT] == ["t_eff"]
    assert routed.buckets[BUCKET_ALL_PASS_WASTEFUL] == ["t_waste"]
    assert routed.buckets[BUCKET_MIXED] == ["t_mix"]
    assert routed.buckets[BUCKET_FIXABLE_FAIL] == ["t_mem"]
    assert routed.buckets[BUCKET_INFRA_ONLY] == ["t_infra"]
    assert len(routed.efficiency_items) == 1
    assert routed.efficiency_items[0].task_id == "t_waste"

    by_id = {item.task_id: item for item in routed.contrast_items}
    assert by_id["t_mix"].contrast_source == "same_task"
    assert by_id["t_mix"].pass_obs is not None
    assert by_id["t_mem"].contrast_source == "trajectory_memory"
    assert by_id["t_mem"].pass_obs is not None

    # Exhaust a task after stuck_n failed reflections -> enters STUCK_FAIL cooldown, then renews after cooldown_m
    ledger.record_reflection("t_hard", made_progress=False)
    ledger.record_reflection("t_hard", made_progress=False)
    hard_fail = [RolloutObservation("t_hard", 0, "s1", 0.0, "graded")]
    r_stuck = route_batch(
        hard_fail,
        ledger=ledger,
        memory=None,
        epoch=1,
        pass_threshold=1.0,
        wasteful_episodes=30,
        wasteful_repeat_ratio=0.5,
        stuck_n=2,
        cooldown_m=2,
        enable_efficiency=True,
    )
    assert r_stuck.buckets[BUCKET_STUCK_FAIL] == ["t_hard"]
    assert ledger.get("t_hard").cooldown_until_epoch == 3

    # At epoch 3 cooldown expires -> window renews and task returns to FIXABLE_FAIL
    r_renewed = route_batch(
        hard_fail,
        ledger=ledger,
        memory=None,
        epoch=3,
        pass_threshold=1.0,
        wasteful_episodes=30,
        wasteful_repeat_ratio=0.5,
        stuck_n=2,
        cooldown_m=2,
        enable_efficiency=True,
    )
    assert r_renewed.buckets[BUCKET_FIXABLE_FAIL] == ["t_hard"]
    assert ledger.get("t_hard").cooldown_cycles == 1


def test_backlog_proposals_taboo_guard_and_portfolio_selection():
    backlog = ProposalBacklog()
    f1 = FindingRecord("f_1", "mod:e0:b0", "agent_loop", "t1", "agent_loop", True, True, PARSE_OK, ["t1"], {})
    f2 = FindingRecord("f_2", "mod:e0:b1", "agent_loop", "t2", "agent_loop", True, True, PARSE_OK, ["t2"], {})
    f3 = FindingRecord("f_3", "mod:e0:b0", "agent_loop", "t3", "agent_loop", True, True, PARSE_OK, ["t3"], {})
    for rec in (f1, f2, f3):
        backlog.add_finding(rec)

    p1 = backlog.create_proposal(
        module="agent_loop",
        step="mod:e0:b0",
        routing=RoutingDecision(
            LANE_INCUMBENT,
            "modify",
            "runtime/agent.py",
            "Check exit code",
            "Avoid blind retry",
            "r",
        ),
        finding=f1,
    )
    backlog.link_finding(p1.proposal_id, f2, step="mod:e0:b1")
    p2 = backlog.create_proposal(
        module="agent_loop",
        step="mod:e0:b0",
        routing=RoutingDecision(LANE_NOVELTY, "add", "", "Add checklist guard", "Preserve task spec", "r"),
        finding=f3,
    )

    picks_a = backlog.select_portfolio("agent_loop", max_lanes=2, seed=42)
    picks_b = backlog.select_portfolio("agent_loop", max_lanes=2, seed=42)
    assert [p.proposal_id for p in picks_a] == [p.proposal_id for p in picks_b]
    assert {p.lane for p in picks_a} == {LANE_INCUMBENT, LANE_NOVELTY}

    # Proposal state machine refuses taboo on first implementation failure
    backlog.transition(p1.proposal_id, step="s1", target_state=STATE_SELECTED)
    backlog.transition(p1.proposal_id, step="s1", target_state=STATE_ATTEMPTED)
    backlog.transition(p1.proposal_id, step="s1", target_state=STATE_REJECTED_IMPLEMENTATION)
    with pytest.raises(ValueError, match="cannot mark taboo"):
        backlog.transition(p1.proposal_id, step="s1", target_state=STATE_TABOO, taboo_after_attempts=2)

    # After 2nd failed attempt, taboo is allowed
    backlog.transition(p1.proposal_id, step="s2", target_state=STATE_SELECTED)
    backlog.transition(p1.proposal_id, step="s2", target_state=STATE_ATTEMPTED)
    backlog.transition(p1.proposal_id, step="s2", target_state=STATE_REJECTED_IMPLEMENTATION)
    backlog.transition(p1.proposal_id, step="s2", target_state=STATE_TABOO, taboo_after_attempts=2)
    assert backlog.proposals[p1.proposal_id].state == STATE_TABOO

    # Promoted transition on p2
    backlog.transition(p2.proposal_id, step="s1", target_state=STATE_SELECTED)
    backlog.transition(p2.proposal_id, step="s1", target_state=STATE_ATTEMPTED)
    backlog.transition(p2.proposal_id, step="s1", target_state=STATE_PROMOTED)
    assert backlog.proposals[p2.proposal_id].state == STATE_PROMOTED


def test_disjoint_rebase_conflict_absorbed_and_gate_reuse():
    base = {"a.py": b"x = 1\n", "b.py": b"y = 1\n"}
    lane1 = {"a.py": b"x = 2\n", "b.py": b"y = 1\n"}
    lane2_disjoint = {"a.py": b"x = 1\n", "b.py": b"y = 2\n"}
    plan = compute_disjoint_rebase(base, lane1, lane2_disjoint)
    assert not plan.conflicts
    assert not plan.absorbed
    assert plan.merged_writes == {"b.py": b"y = 2\n"}
    assert plan.gates_reused == CHANGE_LOCAL_GATES
    assert plan.gates_to_rerun == TREE_WIDE_GATES

    # Conflict on same file with different content
    lane2_conflict = {"a.py": b"x = 99\n", "b.py": b"y = 1\n"}
    conflict_plan = compute_disjoint_rebase(base, lane1, lane2_conflict)
    assert conflict_plan.conflicts == ["a.py"]

    # Absorbed when both lanes wrote identical bytes
    absorbed_plan = compute_disjoint_rebase(base, lane1, dict(lane1))
    assert absorbed_plan.absorbed is True

    assert plan_lane_promotion_order([LANE_NOVELTY, LANE_INCUMBENT], novelty_first=False) == [
        LANE_INCUMBENT,
        LANE_NOVELTY,
    ]
    assert plan_lane_promotion_order([LANE_NOVELTY, LANE_INCUMBENT], novelty_first=True) == [
        LANE_NOVELTY,
        LANE_INCUMBENT,
    ]


def test_program_check_review_health_confirm_rollback_and_history():
    ok, issues = run_program_check({"a.py": b"def ok():\n    return 1\n", "c.yaml": b"k: 1\n"}, ["a.py", "c.yaml"])
    assert ok and not issues

    ok_bad, bad_issues = run_program_check(
        {"broken.py": b"def oops(:\n", "empty.md": b"   \n", "bad.json": b"{invalid"},
        ["broken.py", "empty.md", "bad.json"],
    )
    assert not ok_bad
    assert len(bad_issues) == 3

    # Self-attribute audit catches undefined self.ghost() calls, self.missing reads,
    # resolves same-file base classes, and flags undefined top-level function names.
    ok_attr, attr_issues = run_program_check(
        {
            "cls.py": (
                b"class Base:\n    def helper(self):\n        return 1\n"
                b"class Sub(Base):\n    def run(self):\n        return self.helper() + self.missing_val\n"
                b"def bad_fn(x):\n    return x + unknown_symbol\n"
            )
        },
        ["cls.py"],
    )
    assert not ok_attr
    assert not any("self.helper" in msg for msg in attr_issues)
    assert any("self.missing_val" in msg for msg in attr_issues)
    assert any("unknown_symbol" in msg for msg in attr_issues)

    # Action gate checks
    assert check_action_gate("modify", "a.py", ["b.py"], {"a.py": b"1", "b.py": b"2"}, {"a.py": b"1", "b.py": b"3"})
    assert not check_action_gate("modify", "a.py", ["a.py"], {"a.py": b"1"}, {"a.py": b"2"})
    assert check_action_gate("add", "", ["a.py"], {"a.py": b"long"}, {"a.py": b"s"})
    assert not check_action_gate("add", "", ["new.py"], {"a.py": b"1"}, {"a.py": b"1", "new.py": b"2"})

    # ReviewHealth circuit breaker (3 consecutive skips AND >10% skip rate over >=10 reviews)
    health = ReviewHealth()
    health.record(skipped=True)
    health.record(skipped=True)
    assert not health.tripped
    health.record(skipped=True)
    assert health.tripped

    rate_health = ReviewHealth()
    for idx in range(10):
        # 2 non-consecutive skips out of 10 -> 20% > 10% trips circuit breaker
        rate_health.record(skipped=idx in (1, 5))
    assert rate_health.consecutive_skips == 0
    assert rate_health.tripped is True

    # Confirm / rollback paired comparison
    reg = evaluate_paired_regression(
        {"t1": [1.0], "t2": [1.0], "t3": [1.0]},
        {"t1": [0.0], "t2": [0.0], "t3": [1.0]},
        min_shared=3,
        margin=0.34,
    )
    assert reg is not None and reg["delta"] < -0.34
    assert evaluate_paired_regression({"t1": [1.0]}, {"t1": [0.0]}, min_shared=3, margin=0.34) is None

    # Execution code-break classification: reward=0 is NOT a code break, infra timeout is NOT a code break
    assert is_execution_code_break(RolloutObservation("t1", 0, "s", 0.0, "graded"))[0] is False
    timeout_obs = RolloutObservation("t1", 0, "s", None, "failed", error_reason="AgentTimeoutError")
    assert is_execution_code_break(timeout_obs)[0] is False
    attr_obs = RolloutObservation("t1", 0, "s", None, "failed", error_reason="AttributeError: missing")
    assert is_execution_code_break(attr_obs)[0] is True

    # EvolutionHistory taboo rendering
    hist = EvolutionHistory()
    hist.record(epoch=0, module="tools", change="bad heuristic", verdict="rolled_back")
    rendered = hist.render_for_module("tools")
    assert "DO NOT repeat" in rendered and "bad heuristic" in rendered


def test_finding_salvage_routing_validation_and_reward_blind_redaction():
    # Strict JSON
    parsed, status = parse_finding_json('<contrast_finding>{"task": "t1", "is_culprit": true}</contrast_finding>')
    assert status == PARSE_OK and parsed["is_culprit"] is True

    # Malformed JSON with unescaped inner quote, trailing comma, or literal newline -> salvaged cleanly
    broken = (
        '<contrast_finding>{\n"task": "t1",\n"is_culprit": true,\n'
        '"suggested_change": "add "guard" check",\n}</contrast_finding>'
    )
    salvaged, st2 = parse_finding_json(broken)
    assert st2 == PARSE_SALVAGED and salvaged["is_culprit"] is True
    assert "guard" in salvaged["suggested_change"]

    newline_broken = (
        '<contrast_finding>{"task": "t2", "is_culprit": false, '
        '"divergence": "line1\nline2",}</contrast_finding>'
    )
    salvaged_nl, st_nl = parse_finding_json(newline_broken)
    assert st_nl == PARSE_SALVAGED and salvaged_nl["is_culprit"] is False

    # Missing boolean is_culprit -> PARSE_FAILED
    echo_block = '<contrast_finding>{"task": "t1", "is_culprit": "<true | false>"}</contrast_finding>'
    assert parse_finding_json(echo_block)[1] == PARSE_FAILED

    # Completely unreadable -> PARSE_FAILED
    none_val, st3 = parse_finding_json("not json at all")
    assert st3 == PARSE_FAILED and none_val is None

    # Review verdict validation
    assert parse_review_verdict('<review_verdict decision="accept" reason="General fix"/>')["decision"] == "accept"
    reject_payload = '{"decision": "reject", "reject_class": "proposal", "reason": "Overfit"}'
    assert parse_review_verdict(reject_payload)["reject_class"] == "proposal"
    assert parse_review_verdict('{"decision": "accept|reject", "reason": "echo"}') is None
    assert parse_review_verdict('{"decision": "reject", "reason": "missing class"}') is None

    # Routing validation (positive + negative cases incl. novelty per-file dismissals)
    dec = validate_routing_payload(
        {
            "lane": "incumbent",
            "action": "modify",
            "target_variant": "prompts/system.md",
            "behavioral_delta": "Verify before answering",
            "causal_hypothesis": "Stops premature finish",
            "rationale": "prompts/system.md owns instructions",
        },
        active_files=["prompts/system.md"],
    )
    assert dec.lane == LANE_INCUMBENT and dec.target_file == "prompts/system.md"
    nov = validate_routing_payload(
        {
            "lane": "novelty",
            "action": "add",
            "dismissals": {"prompts/system.md": "Does not cover checklist"},
            "behavioral_delta": "Add checklist",
            "causal_hypothesis": "Prevents dropped steps",
            "rationale": "No checklist exists",
        },
        active_files=["prompts/system.md"],
    )
    assert nov.lane == LANE_NOVELTY and nov.dismissals["prompts/system.md"]
    with pytest.raises(ValueError, match="dismissal"):
        validate_routing_payload(
            {
                "lane": "novelty",
                "action": "add",
                "dismissals": {},
                "behavioral_delta": "Add checklist",
                "causal_hypothesis": "Prevents dropped steps",
                "rationale": "No checklist exists",
            },
            active_files=["prompts/system.md"],
        )
    with pytest.raises(ValueError, match="forbids action"):
        validate_routing_payload(
            {"lane": "novelty", "action": "modify", "behavioral_delta": "x", "rationale": "r"},
            active_files=["prompts/system.md"],
        )
    with pytest.raises(ValueError, match="other_module"):
        validate_routing_payload({"lane": "out_of_scope", "action": "", "rationale": "r"}, active_files=[])
    oos = validate_routing_payload(
        {"lane": "out_of_scope", "action": "", "rationale": "Belongs to tools", "other_module": "tools"},
        active_files=["prompts/system.md"],
    )
    assert oos.lane == LANE_OUT_OF_SCOPE and oos.other_module == "tools"

    # Reward-blind markdown strictly redacts output_excerpt, feedback_excerpt, and error_reason
    obs = RolloutObservation(
        "t1",
        0,
        "s1",
        0.0,
        "graded",
        output_excerpt='{"answer": "ok", "score": 0.0, "f1": 0.25, "exact_match": 0}',
        feedback_excerpt='{"scores": {"score": 0.0}, "verdict": "fail", "note": "missing check"}',
        error_reason="grade=0.0 accuracy=0.0 tool failed",
    )
    blind_md = obs.render_markdown(include_reward=False)
    for forbidden in ("FAILED", '"score": 0.0', '"f1": 0.25', '"exact_match": 0', '"verdict": "fail"', "accuracy=0.0"):
        assert forbidden not in blind_md
    assert "missing check" in blind_md

    # Minimize direction & custom pass_threshold observation extraction + rendering
    min_report = {
        "evaluation_id": "ev-min",
        "snapshot_id": "snap-min",
        "items": [
            {"task_id": "t_good", "status": "graded", "scores": {"latency": 1.2}, "calls": []},
            {"task_id": "t_slow", "status": "graded", "scores": {"latency": 5.5}, "calls": []},
        ],
    }
    min_obs = extract_observations_from_report(
        min_report, metric="latency", direction="minimize", roll_offset=0, max_trace_chars=500
    )
    assert [o.reward for o in min_obs] == [1.2, 5.5]
    assert is_passing(min_obs[0], 2.0, direction="minimize") is True
    assert is_real_failure(min_obs[1], 2.0, direction="minimize") is True
    assert "PASSED (score=1.2)" in min_obs[0].render_markdown(
        include_reward=True, pass_threshold=2.0, direction="minimize"
    )
    assert "FAILED (score=5.5)" in min_obs[1].render_markdown(
        include_reward=True, pass_threshold=2.0, direction="minimize"
    )


def test_editor_deterministic_rebase_and_scope_violation(tmp_path):
    """Test ModularRSIEditor rebase_merge against real SnapshotStore + CandidateWorkspace + ScopeGuard."""
    seed_dir = tmp_path / "seed"
    (seed_dir / "prompts").mkdir(parents=True)
    (seed_dir / "tools").mkdir(parents=True)
    (seed_dir / "prompts" / "system.md").write_text("old", encoding="utf-8")
    (seed_dir / "tools" / "shell.py").write_text("tool", encoding="utf-8")

    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "modular-rsi-ut"))
    root_snap = store.capture(seed_dir, ["prompts/system.md", "tools/shell.py"])
    guard = ScopeGuard(ScopeSpec(editable_globs=("prompts/system.md",), readonly_globs=("tools/shell.py",)))

    editor = ModularRSIEditor(objective="test")
    recorded = {}
    ctx = SimpleNamespace(record=lambda name, payload: recorded.update({name: payload}), llm=None, config={})
    diag = DiagnosisReport(
        parent_snapshot_id=root_snap.snapshot_id,
        summary="rebase",
        plan=json.dumps(
            {
                "mode": "rebase_merge",
                "writes": {"prompts/system.md": base64.b64encode(b"new").decode("ascii")},
                "deletes": [],
            }
        ),
    )
    with store.edit(root_snap, guard) as ws:
        editor.optimize(ws, diag, ctx)
        child = store.create_candidate(root_snap, ws).snapshot
    assert child.files["prompts/system.md"].content == b"new"
    assert recorded["rebase-merge-applied"]["writes"] == ["prompts/system.md"]

    # Out-of-scope write is rejected by real CandidateWorkspace + ScopeGuard
    bad_diag = DiagnosisReport(
        parent_snapshot_id=root_snap.snapshot_id,
        summary="bad",
        plan=json.dumps(
            {"mode": "rebase_merge", "writes": {"tools/shell.py": base64.b64encode(b"hack").decode("ascii")}}
        ),
    )
    with store.edit(root_snap, guard) as ws:
        with pytest.raises(ScopeViolation):
            editor.optimize(ws, bad_diag, ctx)


def test_analyzer_current_files_override_max_evidence_and_new_capability_guard():
    seen_prompts: list[str] = []

    class _StubModel:
        def __init__(self, reply: str):
            self._reply = reply

        async def invoke(self, *, messages):
            seen_prompts.append(messages[-1]["content"])
            return SimpleNamespace(content=self._reply, finish_reason="stop")

    merge_analyzer = ModularRSIMergeAnalyzer(max_evidence_chars=24000, max_attempts=1)
    integ_analyzer = ModularRSIIntegrationAnalyzer(max_attempts=1)
    stale_parent = ScopeView("snap-old", {"prompts/loop.md": b"STALE_BASELINE_TEXT"})

    # Function Merge sees current_module_files override (evolved code) and respects max_evidence_chars
    merge_ctx = OperatorContext(
        call_id="merge-audit",
        config={},
        llm=_StubModel(json.dumps({"needs_merge": True, "merge_plan": "Consolidate loop"})),
        record=lambda *_: None,
    )
    merge_report = merge_analyzer.run(
        {
            "parent": stale_parent,
            "rollout": {},
            "module": "agent_loop",
            "module_files": ("prompts/loop.md",),
            "current_module_files": {"prompts/loop.md": "EVOLVED_CURRENT_TEXT_" + ("x" * 2000)},
            "max_evidence_chars": 1000,
            "diff_text": "+EVOLVED_CURRENT_TEXT",
        },
        merge_ctx,
    )
    assert "EVOLVED_CURRENT_TEXT_" in seen_prompts[-1]
    assert "STALE_BASELINE_TEXT" not in seen_prompts[-1]
    assert "[truncated]" in seen_prompts[-1]
    assert json.loads(merge_report.plan)["needs_merge"] is True

    # Integration analyzer rejects new_capability="yes" even when has_conflict=True
    integ_ctx = OperatorContext(
        call_id="integ-audit",
        config={},
        llm=_StubModel(
            json.dumps(
                {
                    "has_conflict": True,
                    "addressed": "brand new tool",
                    "interaction": "tools",
                    "new_capability": "yes",
                    "repair_plan": "Add brand new parser",
                }
            )
        ),
        record=lambda *_: None,
    )
    integ_report = integ_analyzer.run(
        {
            "parent": stale_parent,
            "rollout": {},
            "module_diffs": "+diff",
            "trajectories": "traj",
        },
        integ_ctx,
    )
    assert json.loads(integ_report.plan)["has_conflict"] is False


def test_experiment_policy_recipe_and_searchqa_variant(tmp_path):
    assert METHOD_FLOWS["modular_rsi"] == "modular_rsi"
    assert "modular_evolution_completed" in NORMAL_ENDINGS["modular_rsi"]
    assert completed(
        {"selected_version": "snap1", "reason": "modular_evolution_completed"},
        recipe={"orchestrator": {"use": "modular_rsi"}},
    )
    overlay = method_recipe("modular_rsi")
    assert overlay["orchestrator"]["use"] == "modular_rsi"

    declarations = {
        "prompt": ["prompts/**"],
        "skill": ["skills/**"],
        "tool": ["tools/**"],
        "code": ["runtime/**"],
        "config": ["agent.yaml"],
    }
    scope_input = {
        "editable": ["prompt", "tool"],
        "readonly": [],
        "modules": {"instructions": ["prompts/system.md"], "tool_use": ["tools/shell.py"]},
    }
    normalized = normalize_scope(scope_input, strategy="modular_rsi", declarations=declarations)
    assert normalized["strategy"] == "modular_rsi"

    # Editing tools/shell.py without trusted_model_gateway must fail
    profile_untrusted = {
        "scope": scope_input,
        "orchestrator": {"use": "modular_rsi", "operators": {}},
        "target": {"runtime": {"trusted_model_gateway": False}},
        "loop": {"max_attempts": 4},
    }
    with pytest.raises(ValueError, match="trusted_model_gateway"):
        compile_policy(profile_untrusted, [], declarations)

    # With trusted_model_gateway=True, compiles cleanly
    profile_trusted = dict(profile_untrusted, target={"runtime": {"trusted_model_gateway": True}})
    scope, _ = compile_policy(profile_trusted, [], declarations)
    assert set(scope["editable"]) == {"prompts/system.md", "tools/shell.py"}

    # Out-of-bounds scope modules must fail
    with pytest.raises(ValueError):
        normalize_scope(
            {
                "editable": ["prompt"],
                "readonly": [],
                "modules": {"bad": ["tools/shell.py"]},
            },
            strategy="modular_rsi",
            declarations=declarations,
        )

    # Validate SearchQA config loads cleanly through real Experiment pipeline via preset
    variant_path = tmp_path / "liteagent-searchqa-modular-rsi.yaml"
    variant_path.write_text(
        yaml.safe_dump(
            {
                "name": "searchqa-modular-rsi",
                "target": {"kind": "agent", "backend": "liteagent", "runtime": {"trusted_model_gateway": True}},
                "scope": scope_input,
                "orchestrator": {"preset": "modular_rsi"},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
                "loop": {"max_attempts": 68, "run_seed": 42},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    doc = yaml.safe_load(variant_path.read_text(encoding="utf-8"))
    assert doc["orchestrator"]["preset"] == "modular_rsi"
    assert doc["loop"]["max_attempts"] == 68
    loaded = load_experiment(variant_path)
    configured = loaded.get("config", loaded)
    # Single-file load must automatically inherit scope.modules into orchestrator.config.modules
    assert configured["orchestrator"]["config"]["modules"] == doc["scope"]["modules"]
    assert configure(configured) is not None
    assert configured["orchestrator"]["use"] == "modular_rsi"
    validate_loop(normalize_config(configured["orchestrator"]["config"]), configured["loop"])

    # Verify Contrast Diagnoser normalize_config
    assert ModularRSIContrastDiagnoser.normalize_config({}, base_dir=PROJECT)["max_attempts"] == 3
    view = ScopeView("s0", {"prompts/system.md": b"hello"})
    assert "prompts/system.md" in view.files


def test_modular_rsi_single_file_inherits_scope_modules_and_validates_locked_module(tmp_path):
    doc = {
        "name": "searchqa-modular-rsi-locked",
        "target": {"kind": "agent", "backend": "liteagent", "runtime": {"trusted_model_gateway": True}},
        "scope": {
            "editable": ["prompt", "tool"],
            "readonly": [],
            "modules": {"instructions": ["prompts/system.md"], "tool_use": ["tools/shell.py"]},
        },
        "orchestrator": {"preset": "modular_rsi", "config": {"locked_module": "instructions"}},
        "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
        "loop": {"max_attempts": 68, "run_seed": 42},
    }
    valid_path = tmp_path / "valid-locked.yaml"
    valid_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    loaded = load_experiment(valid_path)["config"]
    assert loaded["orchestrator"]["config"]["locked_module"] == "instructions"
    assert loaded["orchestrator"]["config"]["modules"] == doc["scope"]["modules"]

    doc["orchestrator"]["config"]["locked_module"] = "nonexistent_module"
    invalid_path = tmp_path / "invalid-locked.yaml"
    invalid_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(ValueError, match="locked_module"):
        load_experiment(invalid_path)
