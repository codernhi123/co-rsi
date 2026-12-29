# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One role's optimization; group scheduling, evaluation and promotion live upstream."""

import copy
from dataclasses import dataclass, replace

from corsi.adapters.worker.agentic.cli import normalize_agent
from corsi.orchestration.operator._artifact_task import (
    check_readonly,
    files_of,
    roles,
)
from corsi.orchestration.operator.optimize.artifact import ArtifactAgent, ArtifactPatch, _Proposal


@dataclass
class _RoleBinding:
    """Effective options exposed to the inherited Optimize implementation and its hooks."""

    objective: str | None = None
    config: dict | None = None


class _Role:
    def __init__(self, *args, **kwargs):
        self._binding = _RoleBinding()
        super().__init__(*args, **kwargs)

    def _bind_role(self, role, ctx):
        # Keep runtime hooks and resources on the shallow execution view. Only
        # the settings record belongs to this invocation.
        bound = copy.copy(self)
        bound.configure_role(role, ctx)
        return bound

    def configure_role(self, role, ctx):
        """Apply the effective settings to this invocation's execution view."""
        self._binding = self._role_binding(role, ctx)

    def optimize(
        self,
        candidate,
        diagnosis,
        ctx,
        *,
        shared_workspace=None,
        evolution_tree=None,
        stage_notes=None,
        coevolution_handoff=None,
    ):
        check_readonly(candidate)
        name = ctx.config.get("agent_id")
        entries = roles(files_of(candidate), ctx.config.get("num_agents"), access=candidate.access)
        role = next((item for item in entries if item["id"] == name), None)
        if role is None:
            raise ValueError("A configured task agent_id is required")
        bound = self._bind_role(role, ctx)
        scoped = _Proposal(candidate, files_of(candidate), role["editable"])
        extra_kwargs = {}
        for k, v in (
            ("shared_workspace", shared_workspace),
            ("evolution_tree", evolution_tree),
            ("stage_notes", stage_notes),
            ("coevolution_handoff", coevolution_handoff),
        ):
            if v is not None:
                extra_kwargs[k] = v
        super(_Role, bound).optimize(scoped, diagnosis, ctx, **extra_kwargs)
        before = files_of(candidate)
        for path in sorted(before.keys() | scoped.files.keys()):
            if before.get(path) == scoped.files.get(path):
                continue
            if path in scoped.files:
                candidate.write_bytes(path, scoped.files[path])
            else:
                candidate.delete(path)


class ArtifactSinglePatch(_Role, ArtifactPatch):
    @property
    def objective(self):
        return self._binding.objective

    @objective.setter
    def objective(self, value):
        self._binding.objective = value

    def _role_binding(self, role, ctx):
        return replace(self._binding, objective=role["objective"])


class _AgentRole(_Role):
    @property
    def config(self):
        return self._binding.config

    @config.setter
    def config(self, value):
        self._binding.config = value

    def _role_binding(self, role, ctx):
        config = dict(self.config, objective=role["objective"])
        role_agents = getattr(self, "role_agents", None)
        if role_agents:
            name = role["id"]
            if name not in role_agents:
                raise ValueError("No Worker binding for task agent: " + name)
            config["agent"] = role_agents[name]
        return replace(self._binding, config=config)


class ArtifactSingleAgent(_AgentRole, ArtifactAgent):
    """Task-role isolation with optional role-specific Worker command bindings."""

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        value = dict(config)
        agents = value.pop("role_agents", {})
        if not isinstance(agents, dict) or any(not isinstance(k, str) or not k for k in agents):
            raise ValueError("role_agents must map task agent IDs to Worker commands")
        result = super().normalize_config(value, base_dir=base_dir)
        if agents and result.get("session"):
            raise ValueError("role_agents cannot override the continuous session driver")
        if agents:
            result["role_agents"] = {key: normalize_agent(agent) for key, agent in agents.items()}
        return result

    def __init__(self, role_agents=None, **config):
        self.role_agents = {key: normalize_agent(agent) for key, agent in (role_agents or {}).items()}
        super().__init__(**config)
        if self.role_agents and self.config.get("session"):
            raise ValueError("role_agents cannot override the continuous session driver")

    @staticmethod
    def session_scope(ctx):
        return ctx.config["agent_id"]
