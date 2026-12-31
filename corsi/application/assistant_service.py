# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bind human approvals to reviewed content without trusting model-supplied execution flags."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from corsi.contracts.assistant import HandoffBrief

EXTERNAL_BACKENDS = frozenset({"codex", "claude", "dsh", "pi"})
_EXTERNAL = EXTERNAL_BACKENDS
_PLAN_KEYS = (
    "dataset",
    "template",
    "target",
    "worker",
    "method",
    "scope",
    "round_limit",
    "max_attempts",
    "num_epochs",
    "counts",
    "token_limit",
    "cost_limit",
    "model",
    "image",
    "execution",
    "sections",
)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_digest(path: Path) -> str:
    if path.resolve() != path or not path.is_file():
        raise ValueError("找不到已核对的配置，或配置指向了其他位置")
    return digest(path.read_bytes())


def write_draft(directory: Path, preview: str, base_sha256: str | None):
    """Publish the exact reviewed YAML, keeping one version for undo."""
    path = directory / "draft.yaml"
    prior = None
    if base_sha256 is not None:
        if path.resolve() != path or not path.is_file():
            raise ValueError("找不到原始草稿")
        prior = path.read_bytes()
        if digest(prior) != base_sha256:
            raise ValueError("草稿已被修改，请重新核对配置")
    if base_sha256 is None and (path.exists() or path.is_symlink()):
        raise ValueError("草稿文件已存在，请重新核对配置")
    content = preview.encode("utf-8")
    current = digest(content)
    if current != base_sha256:
        if prior is not None:
            _write_bytes(directory / "previous.yaml", prior)
        _write_bytes(path, content)
    return current


def _write_bytes(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(content)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _default_dispatch_lock(directory: Path):
    try:
        from corsi.application.assistant_store import dispatch_lock
    except ImportError:
        import importlib.util

        bundled = Path(__file__).with_name("_corsi_assistant_store.py")
        if not bundled.is_file():
            raise
        spec = importlib.util.spec_from_file_location("_corsi_assistant_store", bundled)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        dispatch_lock = module.dispatch_lock
    return dispatch_lock(directory)


def operator_agent_backends(config: dict) -> list[str]:
    """Collect deduplicated operator agent/role_agents backends in declaration order."""
    if not isinstance(config, dict):
        return []
    found: list[str] = []
    operator_maps = []
    orchestrator = config.get("orchestrator")
    if isinstance(orchestrator, dict):
        operator_maps.append(orchestrator.get("operators"))
        orch_cfg = orchestrator.get("config")
        stages = orch_cfg.get("stages") if isinstance(orch_cfg, dict) else None
        if isinstance(stages, dict):
            for stage in stages.values():
                if isinstance(stage, dict):
                    operator_maps.append(stage.get("operators"))
        elif isinstance(stages, list):
            for stage in stages:
                if isinstance(stage, dict):
                    operator_maps.append(stage.get("operators"))
    operator_maps.append(config.get("operators"))
    for ops in operator_maps:
        if not isinstance(ops, dict):
            continue
        for op in ops.values():
            if not isinstance(op, dict):
                continue
            cfg = op.get("config")
            if not isinstance(cfg, dict):
                continue
            agent = cfg.get("agent")
            if isinstance(agent, dict):
                backend = agent.get("backend")
                if isinstance(backend, str) and backend.strip():
                    found.append(backend.strip())
            role_agents = cfg.get("role_agents")
            if isinstance(role_agents, dict):
                for role_agent in role_agents.values():
                    if isinstance(role_agent, dict):
                        backend = role_agent.get("backend")
                        if isinstance(backend, str) and backend.strip():
                            found.append(backend.strip())
    return list(dict.fromkeys(found))


def requires_ack(state):
    summary = state.get("summary") or {}
    backends = {summary.get(key) for key in ("backend", "target", "worker")}
    for role in (state.get("roles") or {}).values():
        backends.add(role.get("backend"))
    host = summary.get("execution") != "container"
    external = any(role.get("external") for role in (state.get("roles") or {}).values())
    return host and (external or bool(backends & _EXTERNAL))


def _resume_plan(content, job, state):
    """Use the frozen execution inputs even for a discussion without a planning turn."""
    plan = dict(state.get("summary") or {})
    host = job.get("host", plan.get("execution") != "container")
    plan["execution"] = "host" if host else "container"
    if not host:
        return plan, False
    try:
        import yaml
    except ImportError:
        # Older embedded hosts may lack a YAML reader. Do not waive consent.
        return plan, True
    try:
        config = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        raise ValueError("无法核对原实验配置") from exc
    if not isinstance(config, dict):
        raise ValueError("无法核对原实验配置")

    def field(*keys):
        value = config
        for key in keys:
            value = value.get(key) if isinstance(value, dict) else None
        return value if isinstance(value, str) else None

    target = field("target", "backend")
    worker = field("worker", "backend")
    op_backends = operator_agent_backends(config)
    operator = next((b for b in op_backends if b in _EXTERNAL), op_backends[0] if op_backends else None)
    if target:
        plan["target"] = target
    if operator or worker:
        plan["worker"] = operator or worker
    external = bool(op_backends or worker in _EXTERNAL or requires_ack(dict(state, summary=plan)))
    return plan, external or not (target or plan.get("target") or field("target", "kind"))


def _experiment(state, action):
    if action == "run_start" and state.get("status") == "review":
        return (state.get("form") or {}).get("name")
    if action in ("run_resume", "run_stop") and state.get("status") == "started":
        return state.get("run_name")
    return None


class AssistantSessionService:
    """A single workspace and authenticated caller. Execution belongs to the host."""

    def __init__(self, store, directory, *, read_job=None, read_run=None, dispatch_lock=None):
        self.store = store
        self.directory = directory
        self.thread_id = directory.name
        self.read_job = read_job
        self.read_run = read_run
        self._dispatch_lock = dispatch_lock

    def recover_dispatch(self, read_state):
        """Reconcile a lost HTTP reply or host exit without ever dispatching again."""
        card = self.store.latest_proposal(self.thread_id)
        if not card or card["status"] != "executing":
            return None
        lock = self._dispatch_lock or _default_dispatch_lock
        with lock(self.directory):
            state = read_state()
            latest = self.store.latest_proposal(self.thread_id)
            if latest != card:
                return state
            name = card["experiment_id"]
            started = False
            if card["action"] == "run_start" and state.get("experiment"):
                job = (self.read_job(name) if self.read_job else None) or {}
                started = job.get("experiment") == state["experiment"]
            if started or state.get("dispatched_proposal_id") == card["proposal_id"]:
                self.store.finish(card["proposal_id"], run_dir=str(self.store.run_directory(name)))
            else:
                self.store.finish(
                    card["proposal_id"],
                    error="服务中断，无法确认操作结果。请先核对实验状态，系统不会自动重试。",
                )
            return state

    def handoff(self, state, facts, clean) -> HandoffBrief:
        """Project only recent conclusions and selected experiment facts into the next planner."""
        summary = state.get("summary") or {}
        plan = {}
        for key in (
            "dataset",
            "execution",
            "target",
            "worker",
            "method",
            "round_limit",
            "max_attempts",
            "num_epochs",
            "token_limit",
            "cost_limit",
            "max_active_workers",
            "max_operator_calls",
        ):
            value = summary.get(key)
            if isinstance(value, (int, float, str)):
                plan[key] = clean(value)[:100] if isinstance(value, str) else value
        recent = []
        users = 0
        for entry in reversed(self.store.history(self.thread_id)):
            if entry["role"] not in ("user", "assistant"):
                continue
            # A run can add many action receipts between prompts. Keep the latest
            # conclusion for each turn without evicting the user's earlier goals.
            if entry["role"] == "assistant" and recent and recent[-1]["role"] == "assistant":
                continue
            recent.append({"role": entry["role"], "text": clean(entry["text"])[:280]})
            users += entry["role"] == "user"
            if users == 3:
                break
        card = self.current(state)
        run = {k: facts[k] for k in ("status", "attempt_count", "best_validation") if k in facts}
        if facts.get("error"):
            run["error"] = clean(facts["error"])[:320]
        reason = (facts.get("report") or {}).get("reason")
        if isinstance(reason, str):
            run["reason"] = clean(reason)[:100]
        return {
            "experiment_id": state.get("run_name") or (state.get("form") or {}).get("name"),
            "plan": plan,
            "run": run,
            "recent": recent[::-1],
            "proposal": {"action": card["action"], "status": card["status"]} if card else None,
        }

    def publish_draft(self, state, preview, prior, *, undo=False):
        """Keep the previous structured inputs alongside a verified one-step YAML backup."""
        base = state.get("draft_sha256")
        if prior and prior.get("draft_sha256") != base:
            raise ValueError("草稿已有更新，请刷新后重试")
        previous = prior.get("preview", "") if prior else ""
        if base and digest(previous.encode("utf-8")) != base:
            raise ValueError("草稿记录与文件不一致")
        current = write_draft(self.directory, preview, base)
        if base == current:
            return
        if undo:
            state.pop("undo_review", None)
        elif base:
            keys = ("form", "plan", "summary", "roles", "overrides", "draft_sha256")
            state["undo_review"] = {key: prior.get(key, {}) for key in keys}
        changes = []
        if base:
            matcher = difflib.SequenceMatcher(None, previous.splitlines(), preview.splitlines(), autojunk=False)
            for op, _, _, start, end in matcher.get_opcodes():
                if op != "equal":
                    changes.extend(range(start + 1, max(start + 1, end) + 1))
        state["changed_lines"] = changes
        state["draft_sha256"] = current
        state["draft_revision"] = state["revision"]

    def undo(self, state, base_sha256):
        if state["status"] != "review" or not state.get("undo_review") or state.get("run_name"):
            raise ValueError("当前没有可撤回的草稿")
        if not base_sha256 or state.get("draft_sha256") != base_sha256:
            raise ValueError("草稿已有更新，请刷新后重试")
        previous = state["undo_review"]
        path = self.directory / "previous.yaml"
        if path.resolve() != path or not path.is_file():
            raise ValueError("找不到上一版草稿")
        data = path.read_bytes()
        if digest(data) != previous["draft_sha256"]:
            raise ValueError("上一版草稿已变化，无法撤回")
        preview = data.decode("utf-8")
        state["revision"] += 1
        self.publish_draft(state, preview, dict(state), undo=True)
        state.update(previous, preview=preview)
        state.pop("experiment", None)
        state.pop("experiment_file", None)

    def _run_config(self, state, name):
        root = Path(self.store.root)
        if Path(name).name != name or name in (".", ".."):
            raise ValueError("无效的实验名")
        run = self.store.run_directory(name)
        for relative in (
            "experiment/reports/experiment.yaml",
            "input/resolved-experiment.yaml",
            "input/recipe.yaml",
            "input/artifact.json",
        ):
            path = run / relative
            if path.exists() or path.is_symlink():
                return path
        if state.get("experiment"):
            path = root / (state.get("experiment_file") or state["experiment"])
            if not path.is_relative_to(root):
                raise ValueError("实验配置不在当前工作区")
            return path
        raise ValueError("无法核对运行配置，请先检查原实验文件")

    def _binding(self, state, action):
        name = _experiment(state, action)
        if not name or state.get("id") != self.thread_id:
            raise ValueError("此会话当前不支持该操作")
        summary = state.get("summary") or {}
        ack = action == "run_start" and requires_ack(state)
        if action == "run_start":
            config = file_digest(self.directory / "draft.yaml")
            if config != state.get("draft_sha256") or config != digest(state["preview"].encode("utf-8")):
                raise ValueError("草稿已变化，请重新核对")
            form = state["form"]
            if form.get("origin") == "mcp":
                root = Path(self.store.root)
                source = root / form["base"]
                if not source.is_relative_to(root) or file_digest(source) != form["source_sha256"]:
                    raise ValueError("原始配置已变化，请重新提交提案")
        else:
            path = self._run_config(state, name)
            if path.resolve() != path or not path.is_file():
                raise ValueError("找不到已核对的配置，或配置指向了其他位置")
            content = path.read_bytes()
            config = digest(content)
        values = {
            key: state.get(key) for key in ("form", "roles", "summary", "experiment", "experiment_file", "run_name")
        }
        values.update(action=action, experiment_id=name, thread_id=self.thread_id)
        if action != "run_start":
            job = self.read_job(name) if self.read_job else None
            if not job or not job.get("started_at") or job.get("run_name") != name:
                raise ValueError("无法核对当前作业，请刷新运行状态")
            if not job.get("experiment") or job["experiment"] != state.get("experiment"):
                raise ValueError("当前作业已绑定其他实验，不能执行原提案")
            if state.get("experiment_uid") != job.get("experiment_uid"):
                raise ValueError("原实验已移除，无法控制同名实验")
            values.update(started_at=job["started_at"], experiment_uid=job.get("experiment_uid"))
            if action == "run_resume":
                summary, ack = _resume_plan(content, job, state)
                values.update(resume_plan=summary, requires_ack=ack)
        binding = digest(json.dumps(values, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        return config, binding, summary, ack

    def _check_control(self, name, action):
        if action == "run_start":
            return
        detail = self.read_run(name) if self.read_run else {}
        status = detail.get("status")
        if detail.get("stop_requested") or status == "stopping":
            raise ValueError("正在停止，请等待执行退出")
        if action == "run_stop":
            if (detail.get("execution") or {}).get("can_stop") is False:
                raise ValueError("无法确认进程身份，不能停止")
            if status != "running":
                raise ValueError("当前作业未在运行，不能停止")
            return
        guidance = detail.get("recovery") or {}
        if guidance or status not in ("stopped", "failed", "interrupted") or detail.get("resume_available") is not True:
            raise ValueError(guidance.get("message") or "当前作业无法恢复，请检查运行记录")

    def prepare_proposal(self, state, action):
        """Validate before persisting a new conversation started by a control button."""
        config, binding, summary, ack = self._binding(state, action)
        experiment = _experiment(state, action)
        self._check_control(experiment, action)
        return dict(
            thread_id=self.thread_id, revision=state["revision"], action=action, experiment=experiment,
            digest=config, binding=binding, summary={key: summary[key] for key in _PLAN_KEYS if key in summary},
            requires_ack=ack,
        )

    def propose(self, state, action):
        return self.store.propose(**self.prepare_proposal(state, action))

    def binding_for(self, state, card):
        try:
            return self._binding(state, card["action"])[:2]
        except (OSError, ValueError, KeyError):
            return None

    def current(self, state):
        check = None if state.get("status") == "planning" else lambda card: self.binding_for(state, card)
        return self.store.latest_proposal(self.thread_id, read_binding=check)

    def decide(self, proposal_id, *, approve, ack, read_state, dispatch):
        """Read the actual receipt under the claim lock, then dispatch its checked inputs once."""
        verified = {}

        def read_binding(card):
            verified.update(read_state())
            return self.binding_for(verified, card)

        decision = self.store.decide(
            proposal_id,
            self.thread_id,
            approve=approve,
            ack=ack,
            read_binding=read_binding,
        )
        if decision["status"] == "superseded":
            raise ValueError("操作绑定的配置已变化，请重新核对")
        if decision["status"] == "rejected":
            return decision
        try:
            self._check_control(decision["experiment_id"], decision["action"])
            result = dispatch(verified, decision)
        except Exception as error:
            reason = getattr(error, "message", None)
            if isinstance(error, ValueError):
                reason = str(error)
            reason = reason or "操作未完成，请检查实验状态和日志"
            self.store.finish(proposal_id, error=reason)
            raise
        return self.store.finish(proposal_id, run_dir=str(result))
