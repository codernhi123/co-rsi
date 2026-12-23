# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed Workspace Worker turns with an optional native conversation."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path

from corsi.adapters.worker.continuous_session import dispatch
from corsi.adapters.worker.continuous_session.container import (
    ContainerSession,
)
from corsi.adapters.worker.continuous_session.manager import SessionManager, write_json
from corsi.adapters.worker.continuous_session.registry import (
    driver_sources,
    resolve_driver,
)

DRIVER_PACKAGE = Path(dispatch.__file__).resolve().parent


def implementation_digest(driver):
    files = [
        Path(__file__),
        *DRIVER_PACKAGE.glob("*.py"),
        *driver_sources(driver),
    ]
    digest = hashlib.sha256()
    entries = []
    for path in set(files):
        label = (
            path.relative_to(DRIVER_PACKAGE) if path.is_relative_to(DRIVER_PACKAGE) else path.name
        )
        entries.append((str(label), hashlib.sha256(path.read_bytes()).digest()))
    for label, content_sha256 in sorted(entries):
        digest.update(label.encode() + b"\0" + content_sha256)
    return digest.hexdigest()


def normalize_session(value, *, base_dir):
    required = {"directory", "scope_id", "backend", "model", "input_fingerprint", "driver"}
    allowed = required | {"enabled", "history_policy", "adapter", "bundle_digest"}
    if not isinstance(value, dict) or set(value) - allowed or not required <= set(value):
        raise ValueError("Invalid session configuration fields")
    result = dict(value)
    if not isinstance(result["directory"], str) or not result["directory"].strip():
        raise ValueError("Session directory is required")
    root = Path(result["directory"])
    if not root.is_absolute():
        if base_dir is None:
            raise ValueError("Session directory must be absolute")
        root = Path(base_dir) / root
    if root.is_symlink():
        raise ValueError("Session directory must not be a symlink")
    result["directory"] = str(root.resolve())
    if not isinstance(result["scope_id"], str) or not re.fullmatch(
        r"[A-Za-z0-9_-]{16,128}", result["scope_id"]
    ):
        raise ValueError("A unique session scope is required")
    if not isinstance(result["model"], str) or not result["model"].strip():
        raise ValueError("A model identity is required")
    if not isinstance(result["input_fingerprint"], str) or not re.fullmatch(
        r"[0-9a-f]{64}", result["input_fingerprint"]
    ):
        raise ValueError("A frozen input fingerprint is required")
    driver, result["adapter"] = resolve_driver(result["backend"], result.get("adapter"))
    result["driver"] = driver.normalize_config(result["driver"])
    result.setdefault("history_policy", "best_effort")
    driver.capabilities.validate_policy(result["history_policy"])
    actual = implementation_digest(driver)
    if result.get("bundle_digest") and result["bundle_digest"] != actual:
        raise ValueError("Session operator implementation changed; start a new run")
    result["bundle_digest"] = actual
    return result


def session_options(config):
    """Read the opt-in switch without changing the frozen default binding."""
    if "session" not in config:
        return None
    value = config["session"]
    if not isinstance(value, dict) or not isinstance(value.get("enabled", False), bool):
        raise ValueError("session.enabled must be boolean")
    return value if value.get("enabled", False) else None


def configure(config, *, base_dir):
    session = normalize_session(config["session"], base_dir=base_dir)
    agent = dict(
        backend="command",
        command=str(Path(sys.executable).absolute()),
        args=[
            str(DRIVER_PACKAGE / "dispatch.py"),
            "--workspace", "{workspace}",
            "--prompt-file", "{prompt_file}",
            "--state-dir", "{state_dir}",
        ],
        env=session["driver"].get("env_names", []),
        stdin=False,
    )
    from corsi.adapters.worker.agentic.cli import normalize_agent

    expected = normalize_agent(agent)
    if "agent" in config and normalize_agent(config["agent"]) != expected:
        raise ValueError("The continuous session driver cannot be bypassed")
    config["agent"] = expected
    sandbox = config.get("sandbox")
    if isinstance(sandbox, dict) and sandbox.get("profile") == "container":
        model = session["model"]
        if sandbox.get("gateway_ref", model) != model:
            raise ValueError("sandbox.gateway_ref must match session.model")
        config["sandbox"] = dict(sandbox, gateway_ref=model)
    return session


def session_location(session, ctx, scope):
    if not isinstance(scope, str) or not scope.strip():
        raise ValueError("session_scope(ctx) must return a non-empty string")
    namespace = ctx.config.get("worker_session")
    if namespace is None:
        raise ValueError("Continuous session requires a managed Worker identity")
    identity = hashlib.sha256(
        json.dumps([namespace, scope, session["scope_id"]]).encode()
    ).hexdigest()
    root = Path(session["directory"])
    if root.is_symlink():
        raise ValueError("Session directory must not be a symlink")
    return dict(session, directory=str(root / identity), scope_id=identity)


class SessionTurn:
    def __init__(self, session, config, ctx, lease, container):
        self.session = session
        self.config = config
        self.ctx = ctx
        self.lease = lease
        self.container = container

    def prepare(self, state):
        if self.container is not None:
            self.container.prepare_session(self.lease, Path(state), self.ctx)
            return
        turn = dict(
            self.lease.turn,
            directory=self.session["directory"],
            model=self.session["model"],
            driver=self.session["driver"],
            adapter=self.session["adapter"],
            history_policy=self.session["history_policy"],
            max_product_bytes=self.config["max_product_bytes"],
        )
        write_json(Path(state) / "session-turn.json", turn)

    def validate_delivery(self, state):
        if self.container is not None:
            self.container.prepare_delivery(self.lease, Path(state))
        receipt = self.lease.validate_delivery()
        if receipt.get("usage"):
            self.ctx.record("native-usage", receipt["usage"])
        continuity_keys = (
            "backend", "attempt_id", "call_key", "sequence", "native_session_id", "resumed",
            "status", "safe_to_resume", "history_evidence", "lifecycle",
        )
        self.ctx.record("session-continuity", {key: receipt.get(key) for key in continuity_keys})


@contextmanager
def worker_turn(config, ctx, parent_id, scope):
    session = session_location(config["session"], ctx, scope)
    binding_config = {key: value for key, value in config.items() if key != "session"}
    binding_config["session"] = {key: value for key, value in session.items() if key != "directory"}
    binding = hashlib.sha256(
        json.dumps(binding_config, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    manager = SessionManager(
        session["directory"], scope_id=session["scope_id"], binding=binding,
        backend=session["backend"],
    )
    container = (
        ContainerSession(session, config) if config["sandbox"]["profile"] == "container" else None
    )
    owner = container.ownership(ctx, binding) if container else nullcontext()
    attempt_id = ctx.config.get("worker_session_attempt", ctx.call_id)
    call_key = ctx.config.get("worker_session_call", ctx.call_id)
    with owner, manager.turn(attempt_id=attempt_id, call_key=call_key, parent_snapshot=parent_id) as lease:
        yield SessionTurn(session, config, ctx, lease, container)
