"""Filter guard verifying LiteAgent + JEV middleware contract & live hook integrity."""

from __future__ import annotations

import ast

import yaml

from corsi.contracts.interfaces import FilterOperator
from corsi.contracts.model_rsi import ModelRef
from corsi.contracts.models import Decision, FileChange, OperatorContext, ScopeView
from corsi.harness.components import validate_agent
from corsi.substrate.configuration import fields, number

_VALID_HOOK_NAMES = frozenset({"before_llm", "after_llm", "before_tool", "after_tool", "before_final"})


class JevHookLiveGuard(FilterOperator):
    """Validates LiteAgent + System-1 JEV middleware hooks, schema, and live rollout telemetry."""

    retry_safe = True

    @classmethod
    def normalize_config(cls, config: dict, *, base_dir) -> dict:
        cfg = fields(
            config,
            dict(
                require_jev_gate=True,
                require_all_hooks_enabled=False,
                max_interface_mismatch_rate=0.0,
                max_mean_jev_latency_ms=500.0,
            ),
        )
        if not isinstance(cfg["require_jev_gate"], bool):
            raise ValueError("require_jev_gate must be boolean")
        if not isinstance(cfg["require_all_hooks_enabled"], bool):
            raise ValueError("require_all_hooks_enabled must be boolean")
        number(cfg["max_interface_mismatch_rate"], "max_interface_mismatch_rate", inclusive=True)
        number(cfg["max_mean_jev_latency_ms"], "max_mean_jev_latency_ms")
        return cfg

    def __init__(
        self,
        *,
        require_jev_gate: bool = True,
        require_all_hooks_enabled: bool = False,
        max_interface_mismatch_rate: float = 0.0,
        max_mean_jev_latency_ms: float = 500.0,
    ) -> None:
        self.require_jev_gate = bool(require_jev_gate)
        self.require_all_hooks_enabled = bool(require_all_hooks_enabled)
        self.max_interface_mismatch_rate = float(max_interface_mismatch_rate)
        self.max_mean_jev_latency_ms = float(max_mean_jev_latency_ms)

    def check(
        self,
        parent: ScopeView,
        candidate: ScopeView,
        diff: tuple[FileChange, ...],
        rollout: dict,
        ctx: OperatorContext,
    ) -> Decision:
        for req in ("components.yaml", "agent.yaml", "prompts/system.md", "runtime/agent.py"):
            if req not in candidate.files:
                return Decision(False, f"Missing required LiteAgent resource: {req}")

        try:
            agent_cfg = validate_agent(candidate.files["agent.yaml"])
        except Exception as exc:
            return Decision(False, f"Invalid agent.yaml: {exc}")

        middlewares = list(agent_cfg.get("rails") or agent_cfg.get("middlewares") or ())
        if self.require_jev_gate and "jev_gate" not in middlewares:
            return Decision(False, "agent.yaml rails/middlewares must keep 'jev_gate' enabled")

        if self.require_all_hooks_enabled and "agent.yaml" in parent.files:
            try:
                parent_cfg = validate_agent(parent.files["agent.yaml"])
                parent_skills = list(parent_cfg.get("skills") or ())
                cand_skills = list(agent_cfg.get("skills") or ())
            except Exception:
                # A parent with unreadable skills cannot establish a pruning baseline.
                parent_skills = ()
                cand_skills = ()
            if parent_skills and not cand_skills:
                return Decision(False, "agent.yaml skills must not be stripped empty during pruning")

        if "jev_gate" in middlewares:
            gate_path = "middleware/jev_gate.py"
            if gate_path not in candidate.files:
                return Decision(False, f"agent.yaml enables jev_gate but {gate_path} is missing")
            try:
                tree = ast.parse(candidate.files[gate_path].decode("utf-8"))
            except (UnicodeDecodeError, SyntaxError) as exc:
                return Decision(False, f"Invalid syntax in {gate_path}: {exc}")
            defined_funcs = {
                node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            if not (defined_funcs & _VALID_HOOK_NAMES):
                return Decision(
                    False,
                    f"{gate_path} must define at least one LiteAgent hook ({sorted(_VALID_HOOK_NAMES)})",
                )
            if self.require_all_hooks_enabled:
                required_hooks = {"before_tool", "after_tool", "before_final"}
                missing_hooks = sorted(required_hooks - defined_funcs)
                if missing_hooks:
                    return Decision(
                        False,
                        f"{gate_path} disabled required JEV hook(s): {missing_hooks}",
                    )

        if "middleware/jev_gate_config.yaml" in candidate.files:
            try:
                gate_cfg = yaml.safe_load(candidate.files["middleware/jev_gate_config.yaml"].decode("utf-8"))
            except yaml.YAMLError as exc:
                return Decision(False, f"Invalid middleware/jev_gate_config.yaml: {exc}")
            if not isinstance(gate_cfg, dict):
                return Decision(False, "middleware/jev_gate_config.yaml must be a mapping")
            thresh = gate_cfg.get("confidence_threshold")
            if thresh is not None and (not isinstance(thresh, (int, float)) or not (0.0 < float(thresh) <= 1.0)):
                return Decision(False, "confidence_threshold must be in (0.0, 1.0]")
            if self.require_all_hooks_enabled:
                if gate_cfg.get("enable_tool_gate") is not True:
                    return Decision(False, "enable_tool_gate must remain true")
                if gate_cfg.get("enable_after_tool_gate") is False:
                    return Decision(False, "enable_after_tool_gate must not be disabled")
                max_cont = gate_cfg.get("max_continues", 2)
                if not isinstance(max_cont, int) or isinstance(max_cont, bool) or max_cont < 1:
                    return Decision(False, "max_continues must be >= 1")
                if thresh is not None and float(thresh) > 0.75:
                    return Decision(False, "confidence_threshold must remain <= 0.75 to keep before_final active")
                at_thresh = gate_cfg.get("after_tool_threshold")
                if at_thresh is not None and float(at_thresh) > 0.78:
                    return Decision(False, "after_tool_threshold must remain <= 0.78 to keep after_tool active")
        elif self.require_all_hooks_enabled and "jev_gate" in middlewares:
            return Decision(False, "Missing required middleware/jev_gate_config.yaml")

        if "model/checkpoint_ref.json" in candidate.files:
            try:
                ModelRef.from_bytes(candidate.files["model/checkpoint_ref.json"])
            except Exception as exc:
                return Decision(False, f"Corrupted model/checkpoint_ref.json: {exc}")

        # Inspect JEV telemetry on rollout outputs when available
        telemetry_rows = []
        for item in rollout.get("items") or ():
            for call in item.get("calls") or ():
                if call.get("stage") != "execute":
                    continue
                out = (call.get("result") or {}).get("output")
                if isinstance(out, dict) and isinstance(out.get("jev_telemetry"), dict):
                    telemetry_rows.append(out["jev_telemetry"])

        if telemetry_rows:
            invalid = sum(1 for row in telemetry_rows if float(row.get("interface_valid", 1.0)) < 0.999)
            timr = invalid / len(telemetry_rows)
            if timr > self.max_interface_mismatch_rate:
                return Decision(
                    False,
                    f"JEV hook TIMR {timr:.3f} exceeds {self.max_interface_mismatch_rate:.3f}",
                )
            lats = [float(row["mean_latency_ms"]) for row in telemetry_rows if float(row.get("gate_calls", 0)) > 0]
            if lats and (sum(lats) / len(lats)) > self.max_mean_jev_latency_ms:
                return Decision(
                    False,
                    f"JEV hook mean latency exceeds {self.max_mean_jev_latency_ms:.1f}ms",
                )

        return Decision(True, "JevHookLiveGuard passed")
