# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Checkpoint an existing native conversation between owned Broker turns."""

import math
import os
import posixpath
import time
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock

from corsi.adapters.worker.continuous_session.manager import (
    TURN_IDENTITY,
    read_json,
    receipt_name,
    write_json,
)
from corsi.kernel.checkpoint.session import (
    clear_pending,
    discard_sequence,
    ensure_root,
    materialize_conversation,
    publish_conversation,
    read_pending,
    write_pending,
)
from corsi.kernel.checkpoint.session import (
    root as session_checkpoint_root,
)
from corsi.substrate.sandbox.agentic import execute_edit
from corsi.substrate.sandbox.client import client_from_environment


def validate_container_session(normalized):
    sandbox, session = normalized["sandbox"], normalized["session"]
    if sandbox["profile"] != "container" or sandbox["gateway_ref"] != session["model"]:
        raise ValueError("Container session requires a Broker image and the session model gateway")
    if session["backend"] == "jiuwenswarm":
        managed = "/opt/corsi-backends/jiuwenswarm"
        expected = dict(
            source_dir=posixpath.join(managed, "sources/jiuwenswarm"),
            core_source_dir=posixpath.join(managed, "sources/agent-core"),
            python_executable=posixpath.join(managed, "venv/bin/python"),
        )
        if any(session["driver"][key] != path for key, path in expected.items()):
            raise ValueError("JiuwenSwarm container session must use the image's pinned runtime")


_JIUWEN_IMAGE_DRIVER = {
    "module": "corsi.adapters.worker.continuous_session.drivers.jiuwenswarm",
    "name": "JiuwenSwarmSessionDriver",
}


def _builtin_jiuwen(adapter):
    return adapter.get("name") == _JIUWEN_IMAGE_DRIVER["name"] and adapter.get("module") in (
        _JIUWEN_IMAGE_DRIVER["module"],
        _JIUWEN_IMAGE_DRIVER["module"].removeprefix("corsi."),
        "corsi.adapters.worker.jiuwenswarm.session",
    )


class ContainerSession:
    def __init__(self, session, config):
        self.session = session
        self.config = config

    @property
    def checkpoint_root(self):
        return session_checkpoint_root(self.session["directory"])

    @contextmanager
    def ownership(self, ctx, binding):
        root = ensure_root(self.checkpoint_root)
        with FileLock(root / "owner.lock", timeout=0):
            self.recover_abandoned_turn(ctx, binding)
            if hasattr(ctx.record, "previous_execution_result"):
                ctx.record.allow_crash_retry()
            yield
            if not hasattr(ctx.record, "previous_execution_result"):
                clear_pending(root)

    def recover_abandoned_turn(self, ctx, binding):
        root = self.checkpoint_root
        pending = root / "pending.json"
        state_path = root.parent / "session.json"
        if not state_path.exists() and not pending.exists():
            return
        state = read_json(state_path)
        if state["binding"] != binding or state["scope_id"] != self.session["scope_id"]:
            raise ValueError("Container checkpoints belong to a different session")
        if not pending.exists():
            # A turn cannot contact the Broker before the host claim is durable.
            if state["status"] == "active":
                state.pop("active_turn")
                state["status"] = "ready"
                write_json(state_path, state)
            return
        claim = read_json(pending)
        if claim["run_id"] != ctx.config["run_id"] or claim["binding"] != binding:
            raise ValueError("Pending container turn belongs to a different session")
        # The host lease has ended. Delete also fences a delayed Broker create.
        broker = client_from_environment()
        if broker.url.geturl() != claim["url"]:
            raise ValueError("Session recovery requires the original Broker endpoint")
        owned = {key: claim[key] for key in ("run_id", "execution_id")}
        if not broker.call("delete", owned).get("cleanup_confirmed"):
            raise ValueError("Previous container session execution is still uncertain")
        previous = claim["previous_state"]
        if state != previous:
            turn = state.get("active_turn", state.get("last_turn", {}))
            if (turn.get("call_key"), turn.get("attempt_id")) != (claim["call_key"], claim["attempt_id"]):
                raise ValueError("Pending container turn differs from the active session")
        committed = None
        if claim["managed"]:
            committed = ctx.record.previous_execution_result(claim["outer_execution_id"])
            if committed is None:
                raise ValueError("Previous outer execution cannot be located")
        if committed and committed["status"] == "completed":
            if state["status"] != "ready" or state["sequence"] != previous["sequence"] + 1:
                raise ValueError("Completed execution is missing its session checkpoint")
        else:
            # Discard even a ready checkpoint if its Optimize result was not admitted.
            discard_sequence(root, previous["sequence"] + 1)
            receipt = receipt_name(self.session["scope_id"], claim["call_key"])
            (root.parent / "receipts" / receipt).unlink(missing_ok=True)
            write_json(state_path, previous)
        clear_pending(root)

    def prepare_session(self, lease, state, ctx):
        turn = lease.turn
        root = self.checkpoint_root
        materialize_conversation(root, turn, state)
        broker = client_from_environment()
        outer_execution_id = os.environ["CORSI_EXECUTION_ID"]
        managed = hasattr(ctx.record, "previous_execution_result")
        write_pending(
            root,
            dict(
                binding=turn["binding"],
                attempt_id=turn["attempt_id"],
                call_key=turn["call_key"],
                run_id=ctx.config["run_id"],
                execution_id=outer_execution_id + ":edit",
                outer_execution_id=outer_execution_id,
                managed=managed,
                previous_state=lease.state,
                url=broker.url.geturl(),
                deadline=min(
                    time.time() + self.config["timeout"],
                    float(os.environ.get("CORSI_EXECUTION_DEADLINE", "inf")),
                ),
            ),
        )
        payload = {key: value for key, value in turn.items() if key != "receipt_path"}
        for key in ("model", "driver", "adapter", "history_policy"):
            payload[key] = self.session[key]
        if _builtin_jiuwen(payload["adapter"]):
            payload["adapter"] = _JIUWEN_IMAGE_DRIVER
        payload["max_product_bytes"] = self.config["max_product_bytes"]
        write_json(state / "broker-session.json", payload)

    def execute(self, command, root, ctx):
        broker = client_from_environment()
        if "native_session_v1" not in broker.health().get("capabilities", ()):
            raise ValueError("Upgrade the Broker to support native container sessions")
        task = None
        if self.session["backend"] == "jiuwenswarm":
            driver = self.session["driver"]
            task = dict(
                backend="jiuwenswarm",
                worker=True,
                native_session=True,
                config=dict(model_name=self.session["model"], max_tokens=driver["max_tokens"]),
                max_turns=driver["max_turns"],
                upstream_stream=True,
            )
        command = dict(
            command,
            workspace="/tmp/task",
            stdin=None,
            argv=["/opt/corsi-env/bin/python", "-B", "-m", "corsi.adapters.worker.continuous_session.sandbox_session"],
        )
        result = execute_edit(self.config, command, root, ctx, client=broker, task=task, record_result=False)
        if result["status"] == "completed":
            # Keep private conversation bytes outside ordinary execution artifacts.
            (root / "state/conversation").rename(root / "conversation")
        return result

    def prepare_delivery(self, lease, state):
        turn = lease.turn
        receipt = read_json(state / "broker-session-receipt.json")
        # Native v1 images echo the lease identity without the new call key.
        # Match all the original identity fields before accepting that receipt.
        identity = (*TURN_IDENTITY, "parent_snapshot")
        if "call_key" not in receipt and _builtin_jiuwen(self.session["adapter"]):
            identity = tuple(key for key in identity if key != "call_key")
        for key in identity:
            if receipt.get(key) != turn[key]:
                raise ValueError("Container session receipt does not match the leased turn")
        session = receipt.get("native_session_id")
        finished_at = receipt.get("finished_at")
        claim = read_pending(self.checkpoint_root)
        if type(finished_at) not in (int, float) or not math.isfinite(finished_at) or finished_at > claim["deadline"]:
            raise ValueError("Container session delivery exceeded its deadline")
        invalid = "Container turn did not return a verified native checkpoint"
        if receipt.get("status") != "completed" or receipt.get("safe_to_resume") is not True:
            raise ValueError(invalid)
        if not isinstance(session, str) or not session or turn["previous_session_id"] not in (None, session):
            raise ValueError(invalid)
        publish_conversation(self.checkpoint_root, turn["sequence"], state.parent / "conversation")
        write_json(Path(turn["receipt_path"]), dict(receipt, call_key=turn["call_key"]))
