# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded child-process lifetime for adapter runs (POSIX session)."""

import asyncio
import os
import signal
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_BYPASS_CHILD_LOOPBACK_PROXY = ContextVar("bypass_child_loopback_proxy", default=False)
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
_MINIMAL_ENV_NAMES = frozenset(
    {
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "TMP",
        "TEMP",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "CORSI_EXECUTION_SCOPES",
    }
)


def minimal_environment():
    """Return the allowlisted base environment for isolated child processes."""
    return {name: value for name, value in os.environ.items() if name.upper() in _MINIMAL_ENV_NAMES}


@contextmanager
def bypass_child_loopback_proxy():
    """Let supervised children reach a trusted loopback service directly."""
    token = _BYPASS_CHILD_LOOPBACK_PROXY.set(True)
    try:
        yield
    finally:
        _BYPASS_CHILD_LOOPBACK_PROXY.reset(token)


def _child_environment(env):
    if not _BYPASS_CHILD_LOOPBACK_PROXY.get():
        return env
    result = dict(env)
    for key, fallback in (("NO_PROXY", "no_proxy"), ("no_proxy", "NO_PROXY")):
        configured = env.get(key, env.get(fallback, ""))
        if configured.strip() == "*":
            result[key] = configured
            continue
        existing = (item.strip() for item in configured.split(","))
        result[key] = ",".join(dict.fromkeys((*filter(None, existing), *_LOOPBACK_HOSTS)))
    return result


class ExecutionUncertain(RuntimeError):
    """A previous call cannot yet be proven terminated and safe to resume."""


class _Scope:
    def __init__(self):
        if os.name == "nt":
            raise RuntimeError("Pure native Windows is unsupported; run CO-RSI inside WSL2 + Docker")
        self.pid = None
        self.assigned = False
        self.closed = False
        self.strategy = "posix_session"
        self.handle = None

    def attach(self, pid):
        self.pid = pid
        self.assigned = True

    def close(self):
        if self.closed:
            return
        if self.pid is not None and self.assigned:
            try:
                os.killpg(self.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.closed = True


def process_alive(pid):
    """Inspect an owned test/run PID; do not treat permission errors as death."""
    if os.name == "nt":
        raise RuntimeError("Pure native Windows is unsupported; run CO-RSI inside WSL2 + Docker")
    try:
        os.kill(pid, 0)
        stat = Path(f"/proc/{pid}/stat")
        if stat.exists() and stat.read_text().rpartition(") ")[2].startswith("Z"):
            return False
        return True
    except ProcessLookupError:
        return False


async def _wait_owned(task):
    """Join an owned task despite repeated caller cancellation.

    Return the cancellation for the owner to propagate after securing the
    spawned process or completing cleanup. Never cancel the owned task.
    """
    cancellation = None
    while True:
        try:
            return await asyncio.shield(task), cancellation
        except asyncio.CancelledError as error:
            if task.cancelled():
                raise
            cancellation = error


class ProcessRun:
    """Attach the scope before writing the request; always kill descendants on exit.

    communicate is shielded so a deadline/cancel does not discard buffered output.
    This controls lifetime via a dedicated POSIX session, not filesystem/network access.
    """

    def __init__(self):
        self.process = None
        self.communication = None
        self.scope = None
        self._scope_identity = None
        self.stdout = b""
        self.stderr = b""
        self.reason = "not_started"
        self.cleanup_error = None
        self.stdout_truncated = False
        self.stderr_truncated = False
        self._parent_pipe = None
        self.fail_on_output_limit = False

    @property
    def state(self):
        return {
            "pid": self.process.pid if self.process else None,
            "returncode": self.process.returncode if self.process else None,
            "termination_reason": self.reason,
            "strategy": self.scope.strategy if self.scope else None,
            "scope_assigned": self.scope.assigned if self.scope else False,
            "scope_closed": self.scope.closed if self.scope else False,
            "process_exited": self.process is not None and self.process.returncode is not None,
            "cleanup_error": self.cleanup_error,
        }

    async def execute(
        self,
        command,
        payload,
        *,
        cwd,
        env,
        timeout,
        output_limit=None,
        merge_stderr=False,
        fail_on_output_limit=False,
        on_stdout=None,
    ):
        if output_limit is not None and (type(output_limit) is not int or output_limit <= 0):
            raise ValueError("Output limit must be a positive integer")
        if on_stdout is not None and (output_limit is None or merge_stderr):
            raise ValueError("Streaming stdout requires a separate bounded pipe")
        env = _child_environment(env)
        self.fail_on_output_limit = fail_on_output_limit
        try:
            self.scope = _Scope()
            reader, writer = os.pipe()
            self._parent_pipe = (reader, writer)
            launch = {"start_new_session": True, "pass_fds": (reader,)}
            command = [
                sys.executable,
                str(Path(__file__).with_name("_parent_guard.py")),
                str(reader),
                *command,
            ]
            root = env.get("CORSI_EXECUTION_SCOPES")
            from corsi.substrate.process.process_scope import (
                ProcessProbe,
                async_admission,
                register,
            )

            # Admission covers launch and identity publication. The guard waits
            # on the pipe until registration is durable, then checks admission.
            async with async_admission(root):
                pending = None
                if root:
                    import uuid

                    from corsi.substrate.process.process_scope import write_record

                    pending = Path(root) / ("pending-" + uuid.uuid4().hex)
                    write_record(pending, dict(source="native-agent", owner=os.getpid()))
                spawn = asyncio.create_task(
                    asyncio.create_subprocess_exec(
                        *command,
                        cwd=cwd,
                        env=env,
                        **launch,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.PIPE,
                    )
                )
                self.process, cancellation = await _wait_owned(spawn)
                self.scope.attach(self.process.pid)
                self._scope_identity = ProcessProbe().identity(self.process.pid)
                if root:
                    register(root, self.process.pid, source="native-agent")
                    pending.unlink()
                if self._parent_pipe is not None:
                    os.close(self._parent_pipe[0])
                    self._parent_pipe = (None, self._parent_pipe[1])
                    os.write(self._parent_pipe[1], b"1")
            if cancellation is not None:
                raise cancellation
            self.communication = asyncio.create_task(
                self.process.communicate(payload)
                if output_limit is None
                else self._communicate_bounded(payload, output_limit, on_stdout)
            )
            self.stdout, self.stderr = await asyncio.wait_for(asyncio.shield(self.communication), timeout)
            if fail_on_output_limit and (self.stdout_truncated or self.stderr_truncated):
                raise RuntimeError("AgentOutputLimitExceeded: process output exceeded its byte limit")
            self.reason = "exited"
            return self.stdout, self.stderr
        except TimeoutError:
            self.reason = "timeout"
            raise
        except asyncio.CancelledError:
            self.reason = "cancelled"
            raise
        except Exception:
            self.reason = "error"
            raise
        finally:
            cleanup = asyncio.create_task(self._cleanup())
            _, cancellation = await _wait_owned(cleanup)
            if self._parent_pipe is not None:
                for descriptor in self._parent_pipe:
                    if descriptor is not None:
                        os.close(descriptor)
                self._parent_pipe = None
            if self.cleanup_error:
                raise ExecutionUncertain("Agent cleanup unconfirmed: " + self.cleanup_error)
            # Retain closed identities, but never signal a reused historical group.
            if self.process is not None and env.get("CORSI_EXECUTION_SCOPES"):
                import json

                from corsi.substrate.process.process_scope import write_record

                record = Path(env["CORSI_EXECUTION_SCOPES"]) / str(self.process.pid)
                if record.exists():
                    row = json.loads(record.read_bytes())
                    write_record(record, dict(row, confirmed_empty=True), replace=True)
            if cancellation is not None:
                self.reason = "cancelled"
                raise cancellation

    async def _communicate_bounded(self, payload, limit, on_stdout):
        """Drain without unbounded memory; reap background children on exit."""

        async def drain(stream, field):
            output = bytearray()
            if stream is None:
                return b""
            while True:
                chunk = await stream.read(64 * 1024)
                if not chunk:
                    break
                remaining = limit - len(output)
                output.extend(chunk[:remaining])
                if on_stdout is not None and field == "stdout_truncated" and remaining:
                    on_stdout(chunk[:remaining])
                if len(chunk) > remaining:
                    setattr(self, field, True)
                    if self.fail_on_output_limit:
                        self.scope.close()
            return bytes(output)

        readers = [
            asyncio.create_task(drain(self.process.stdout, "stdout_truncated")),
            asyncio.create_task(drain(self.process.stderr, "stderr_truncated")),
        ]
        try:
            try:
                self.process.stdin.write(payload)
                await self.process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                self.process.stdin.close()
            # Process.wait() may wait for inherited pipe EOF. Observe exit first,
            # then close the scope so background descendants release those pipes.
            while self.process.returncode is None:
                await asyncio.sleep(0.02)
            self.scope.close()
            result = await asyncio.gather(*readers)
            await self.process.wait()
            return tuple(result)
        finally:
            for reader in readers:
                if not reader.done():
                    reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)

    async def _cleanup(self):
        import time

        deadline = time.monotonic() + 5
        try:
            if self.scope:
                self.scope.close()
        except Exception as error:
            self.cleanup_error = type(error).__name__
        if self.process is None:
            return
        if self.process.returncode is None:
            try:
                self.process.kill()
            except ProcessLookupError:
                pass
        try:
            if self.communication is None:
                self.communication = asyncio.create_task(self.process.communicate())
            self.stdout, self.stderr = await asyncio.wait_for(
                asyncio.shield(self.communication), max(0.001, deadline - time.monotonic())
            )
            await asyncio.wait_for(self.process.wait(), max(0.001, deadline - time.monotonic()))
            from corsi.substrate.process.process_scope import confirm_empty

            await asyncio.to_thread(
                confirm_empty,
                {self.process.pid},
                deadline=deadline,
                terminate=True,
                identities={self.process.pid: self._scope_identity["start"]} if self._scope_identity else None,
            )
        except Exception as error:
            self.cleanup_error = type(error).__name__
            if self.communication and not self.communication.done():
                self.communication.cancel()
                await asyncio.gather(self.communication, return_exceptions=True)
