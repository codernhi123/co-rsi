# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""POSIX supervised calls with durable results and parent-death cleanup.

Execution ownership is proven by held locks and supervisor completion, never by
PID existence alone. This manages process groups, not an OS filesystem sandbox.
"""

import base64
import dataclasses
import enum
import hashlib
import importlib
import json
import math
import os
import select
import signal
import subprocess
import sys
import time
import traceback
import zlib
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from filelock import lock_descriptor

from corsi.contracts import evaluation, interfaces, model_rsi, models
from corsi.contracts.benchmark import Task
from corsi.contracts.evaluation import ExecutionUncertain as ExecutionUncertain
from corsi.contracts.evaluation import Recovery
from corsi.contracts.wire import resolve_wire_dataclass
from corsi.substrate.execution.output_capture import OutputCapture
from corsi.substrate.process.environment import child_environment, environment_bindings
from corsi.substrate.process.offline import OFFLINE_ENV, is_offline
from corsi.substrate.process.process_scope import (
    ProcessProbe,
    close_admission,
    confirm_empty,
    records,
    register,
)
from corsi.substrate.process.pythonpath import (
    active_pythonpath,
    append_worker_pythonpath,
    filtered_pythonpath_value,
)
from corsi.substrate.storage._archive_storage import durable_publish, encode_json
from corsi.substrate.telemetry.log_redaction import secrets_from
from corsi.substrate.telemetry.runtime_logging import (
    AppendLog,
    emit,
    run_log_scope,
    worker_sdk_logging,
)

_LEGACY_CONTEXT_TYPES = frozenset(
    {"DiagnoseContext", "OptimizeContext", "FilterContext", "GateContext", "ExperienceContext"}
)


class ExecutionFailed(RuntimeError):
    def __init__(self, result):
        super().__init__(result.get("reason", result["status"]))
        self.result = result
        self.retryable = result.get("retryable", False)

    @property
    def timed_out(self):
        return self.result.get("status") == "timeout" or (
            self.result.get("failure_kind") == "SandboxError"
            and str(self) == "SandboxError: Sandbox execution deadline reached"
        )


class RecoverableExecutionError(RuntimeError):
    """Explicitly safe to retry after the old process group has ended."""


def encode(value):
    # One immutable byte buffer per content identity, shared by repeated views.
    # Keep the payload self-contained so archive relocation/recovery needs no cache.
    buffers = {}
    result = _encode(value, buffers)
    return {"$wire_buffers": buffers, "value": result} if buffers else result


def decode(value):
    if isinstance(value, dict) and "$wire_buffers" in value:
        return _decode(value["value"], value["$wire_buffers"], {})
    return _decode(value, {}, {})


def _encode(value, buffers):
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        fields = {}
        for field in dataclasses.fields(value):
            if isinstance(value, Task) and field.name == "execution_input" and value.execution_input is None:
                continue
            fields[field.name] = _encode(getattr(value, field.name), buffers)
        payload = {"$type": type(value).__name__, "fields": fields}
        cls = type(value)
        cls_module = cls.__module__
        if (
            cls_module.startswith("corsi.")
            and cls_module not in (
                models.__name__,
                interfaces.__name__,
                model_rsi.__name__,
                evaluation.__name__,
            )
            and resolve_wire_dataclass(cls.__name__) is cls
        ):
            payload["$module"] = cls_module
        return payload
    if isinstance(value, Path):
        return {"$path": str(value)}
    if isinstance(value, enum.Enum):
        return {
            "$enum": {
                "module": type(value).__module__,
                "name": type(value).__qualname__,
                "value": _encode(value.value, buffers),
            }
        }
    if isinstance(value, frozenset):
        return {"$frozenset": [_encode(v, buffers) for v in sorted(value, key=repr)]}
    if isinstance(value, set):
        return {"$set": [_encode(v, buffers) for v in sorted(value, key=repr)]}
    if isinstance(value, bytes):
        if len(value) >= 4096:
            digest = hashlib.sha256(value).hexdigest()
            if digest not in buffers:
                packed = zlib.compress(value, level=1)
                compressed = len(packed) < len(value)
                buffers[digest] = dict(
                    size=len(value),
                    codec="zlib" if compressed else "raw",
                    data=base64.b64encode(packed if compressed else value).decode(),
                )
            return {"$buffer": digest}
        return {"$bytes": base64.b64encode(value).decode()}
    if isinstance(value, tuple):
        return {"$tuple": [_encode(v, buffers) for v in value]}
    if isinstance(value, dict) or hasattr(value, "items"):
        return {"$map": [[key, _encode(v, buffers)] for key, v in value.items()]}
    if isinstance(value, list):
        return [_encode(v, buffers) for v in value]
    return value


def _decode(value, buffers, cache):
    if isinstance(value, list):
        return [_decode(v, buffers, cache) for v in value]
    if not isinstance(value, dict):
        return value
    if "$buffer" in value:
        digest = value["$buffer"]
        if digest not in cache:
            row = buffers[digest]
            size = row["size"]
            if type(size) is not int or size < 0:
                raise ValueError("Invalid wire buffer size")
            data = base64.b64decode(row["data"], validate=True)
            if row["codec"] == "zlib":
                stream = zlib.decompressobj()
                data = stream.decompress(data, size + 1)
                if not stream.eof or stream.unused_data or stream.unconsumed_tail:
                    raise ValueError("Invalid compressed wire buffer")
            elif row["codec"] != "raw":
                raise ValueError("Unknown wire buffer codec")
            if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                raise ValueError("Wire buffer identity mismatch")
            cache[digest] = data
        return cache[digest]
    if "$map" in value:
        return {key: _decode(v, buffers, cache) for key, v in value["$map"]}
    if "$bytes" in value:
        return base64.b64decode(value["$bytes"], validate=True)
    if "$tuple" in value:
        return tuple(_decode(v, buffers, cache) for v in value["$tuple"])
    if "$frozenset" in value:
        return frozenset(_decode(v, buffers, cache) for v in value["$frozenset"])
    if "$set" in value:
        return set(_decode(v, buffers, cache) for v in value["$set"])
    if "$path" in value:
        return Path(value["$path"])
    if "$enum" in value:
        info = value["$enum"]
        mod_name = str(info.get("module") or "")
        if not mod_name.startswith("corsi.") or not all(p.isidentifier() for p in mod_name.split(".")):
            raise ValueError(f"Unsupported enum module on wire: {mod_name!r}")
        mod = importlib.import_module(mod_name)
        target = mod
        for part in str(info.get("name") or "").split("."):
            if not part.isidentifier():
                raise ValueError(f"Unsupported enum name on wire: {info.get('name')!r}")
            target = getattr(target, part)
        if not (isinstance(target, type) and issubclass(target, enum.Enum)):
            raise ValueError(f"Wire target is not an Enum: {target!r}")
        return target(_decode(info.get("value"), buffers, cache))
    if "$type" in value:
        type_name = value["$type"]
        if type_name in _LEGACY_CONTEXT_TYPES:
            cls = models.OperatorContext
            allowed = {f.name for f in dataclasses.fields(cls)}
            fields = {
                k: _decode(v, buffers, cache)
                for k, v in value["fields"].items()
                if k in allowed
            }
            return cls(**fields)
        cls = (
            getattr(models, type_name, None)
            or getattr(interfaces, type_name, None)
            or getattr(model_rsi, type_name, None)
            or getattr(evaluation, type_name, None)
            or resolve_wire_dataclass(type_name, module=value.get("$module"))
        )
        if type_name in ("Task", "Recovery"):
            cls = {"Task": Task, "Recovery": Recovery}[type_name]
        if cls is None or not dataclasses.is_dataclass(cls):
            raise ValueError("Unrecognized result type")
        fields = {k: _decode(v, buffers, cache) for k, v in value["fields"].items()}
        if cls is models.OperatorContext:
            fields.pop("inputs", None)
        elif cls is models.OpSpec:
            fields.pop("extra_inputs", None)
        elif cls in (
            models.SelectInput,
            models.RolloutInput,
            models.DiagnoseInput,
            models.FilterInput,
            models.GateInput,
        ):
            fields.pop("extra", None)
        if cls is models.DiagnosisReport and "summary_markdown" in fields:
            if "summary" in fields:
                raise ValueError("Ambiguous diagnosis summary fields")
            fields["summary"] = fields.pop("summary_markdown")
        return cls(**fields)
    return {k: _decode(v, buffers, cache) for k, v in value.items()}


def publish(path, value, *, replace=False):
    durable_publish(Path(path), encode_json(value), replace=replace)


def read(path):
    return json.loads(Path(path).read_bytes())


def format_failure_result(execution_id, started_at, exc, *, initialized):
    """Build a serialized worker failure result payload preserving retry/billing metadata."""
    from corsi.contracts.benchmark import AdapterError
    from corsi.substrate.metering.llm_meter import BudgetExhausted, MeterPersistenceError

    facts = getattr(exc, "facts", {})
    result = dict(
        execution_id=execution_id,
        started_at=started_at,
        status="failed",
        reason=f"{type(exc).__name__}: {exc}",
        retryable=isinstance(exc, RecoverableExecutionError)
        or (isinstance(exc, AdapterError) and exc.retryable),
        fatal=not initialized or getattr(exc, "fatal", False) or isinstance(exc, MeterPersistenceError),
        budget_exhausted=isinstance(exc, BudgetExhausted),
        failure_kind=type(exc).__name__,
        cancelled=getattr(exc, "cancelled", False),
        facts=facts,
    )
    if isinstance(exc, AdapterError):
        result["wait"] = exc.wait
    http_status = getattr(exc, "status_code", None)
    if http_status is None:
        http_status = getattr(exc, "http_status", None)
    if http_status is None and isinstance(facts, dict):
        http_status = facts.get("http_status")
    if http_status is not None:
        result["http_status"] = http_status
    rate_limited = (
        bool(getattr(exc, "rate_limited", False))
        or (isinstance(facts, dict) and bool(facts.get("rate_limited")))
        or http_status == 429
    )
    if rate_limited:
        result["rate_limited"] = True
    return result


def prepare_worker_environment(directory, request):
    """Populate standard child-process scope environment variables before execution."""
    if os.name != "nt":
        os.environ["CORSI_EXECUTION_SCOPES"] = str(directory / "child-scopes")
    os.environ["CORSI_SANDBOX_SCOPES"] = str(directory / "sandbox-scopes")
    os.environ["CORSI_EXECUTION_ID"] = request["execution_id"]
    os.environ["CORSI_EXECUTION_DEADLINE"] = str(request["deadline"])
    if request.get("model") is not None:
        model_context = request["model"]["context"]
        os.environ["CORSI_WORKER_RUN_ID"] = model_context["run_id"]
        if model_context.get("snapshot_id") is not None:
            os.environ["CORSI_WORKER_PARENT"] = model_context["snapshot_id"]
    if request.get("workspace"):
        os.environ["CORSI_WORKER_PARENT"] = request["workspace"]["parent_id"]
    workspace_pythonpath = request.get("pythonpath")
    if isinstance(workspace_pythonpath, (list, tuple)):
        append_worker_pythonpath(workspace_pythonpath)


def _kill_group(pid, identity=None):
    if identity is not None:
        current = ProcessProbe().identity(pid)
        if current is not None and current["start"] != identity["start"]:
            raise ExecutionUncertain("Refusing to signal a reused worker identity")
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # A group can become non-signalable as its last member exits. Only a
        # complete observation with no live member permits skipping this signal;
        # wait/reaping and two empty observations are still required afterwards.
        observation = ProcessProbe().observe({pid})
        if not observation.get("complete") or any(not row["zombie"] for row in observation["members"]):
            raise


def _close_process_scope(worker, worker_identity, scope_directory):
    # Admission persistence and registration reads may consume wall time on a
    # slow filesystem. They must not spend the subsequent observation window.
    close_admission(scope_directory, time.monotonic() + 5)
    _kill_group(worker.pid, worker_identity)
    worker.wait(timeout=5)
    owned = records(scope_directory)
    groups = {row["pgid"] for row in owned if not row.get("confirmed_empty")}
    proof = confirm_empty(
        groups,
        deadline=time.monotonic() + 5,
        terminate=True,
        identities={row["pid"]: row["start"] for row in owned},
    )
    proof.update(registrations=owned, admission_closed=True, in_flight=0)
    return proof


def _supervise(directory, owner_fd, parent_fd, worker_module=None):
    directory = Path(directory)
    worker = None
    capture = None
    entrypoint = worker_module or __name__
    try:
        request = read(directory / "request.json")
        # The supervisor owns lifecycle only; workers read their own inputs.
        request = {key: request[key] for key in ("execution_id", "deadline")}
        scope_directory = directory / "child-scopes"
        scope_directory.mkdir(exist_ok=True)
        worker = subprocess.Popen(
            [sys.executable, "-m", entrypoint, "worker", str(directory)],
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        worker_identity = register(scope_directory, worker.pid, source="worker")
        capture = OutputCapture(worker.stdout, directory / "worker.log", secrets_from(request)).start()
        publish(
            directory / "owner.json",
            dict(pid=worker.pid, execution_id=request["execution_id"], started_at=time.time()),
        )
        reason = None
        while worker.poll() is None:
            if (directory / "cancel").exists():
                reason = "cancelled"
                break
            if time.time() >= request["deadline"]:
                reason = "timeout"
                break
            ready, _, _ = select.select([parent_fd], [], [], 0.02)
            if ready and not os.read(parent_fd, 1):
                reason = "scheduler_exited"
                break
        proof = _close_process_scope(worker, worker_identity, scope_directory)
        capture.finish()
        # All surviving members belong to this newly created process group.
        # SIGKILL is sent even after the leader exits, to stop background children.
        publish(
            directory / "finished.json",
            dict(
                execution_id=request["execution_id"],
                status=reason or ("completed" if worker.returncode == 0 else "failed"),
                returncode=worker.returncode,
                ended_at=time.time(),
                termination=proof,
            ),
        )
    except Exception as exc:
        # Preserve uncertainty, but stop all ranges whose recorded ownership is
        # still identifiable. Never signal a group whose leader identity changed.
        try:
            for row in records(directory / "child-scopes"):
                if not row.get("confirmed_empty"):
                    _kill_group(row["pid"], row)
        except Exception as cleanup_error:
            exc.add_note("Additional scope cleanup failed: " + type(cleanup_error).__name__)
        publish(
            directory / "termination-error.json",
            dict(
                confirmed=False,
                error=type(exc).__name__,
                reason=str(exc),
                at=time.time(),
                evidence=getattr(exc, "evidence", {}),
            ),
        )
        raise
    finally:
        if worker is not None and worker.poll() is None:
            _kill_group(worker.pid)
            worker.wait()
        if capture is not None:
            capture.finish()
        os.close(parent_fd)
        os.close(owner_fd)


def _construct_plain(spec):
    cls = importlib.import_module(spec["module"])
    for part in spec["name"].split("."):
        cls = getattr(cls, part)
    return cls(**spec.get("config", {}))


def _work(directory):
    """Generic plain-callable child worker entrypoint for substrate-only tasks."""
    directory = Path(directory)
    request = read(directory / "request.json")
    prepare_worker_environment(directory, request)
    started_at = time.time()
    initialized = False
    try:
        operator = _construct_plain(request["operator"])
        args = decode(request.pop("args"))
        kwargs = decode(request.pop("kwargs", {}))
        method = getattr(operator, request["method"])
        initialized = True
        value = method(*args, **kwargs)
        result = dict(
            execution_id=request["execution_id"],
            started_at=started_at,
            status="completed",
            value=encode(value),
        )
    except Exception as exc:
        result = format_failure_result(request["execution_id"], started_at, exc, initialized=initialized)
    result["ended_at"] = time.time()
    publish(directory / "result.json", result)


def run_worker_entrypoint(work_fn):
    """Run a supervised worker directory with unified SDK and RunEvents logging."""
    target = sys.argv[2]
    request = read(Path(target) / "request.json")
    with worker_sdk_logging(target, request):
        context = request.get("event_context")
        if context:
            from types import SimpleNamespace

            from corsi.substrate.storage.run_events import RunEvents, event_scope

            events = RunEvents(
                SimpleNamespace(directory=Path(target), run_id=context["run_id"]),
                observation_options=dict(batch_size=1),
            )
            try:
                with (
                    event_scope(events, context),
                    run_log_scope(target, context["run_id"], config=request),
                ):
                    work_fn(target)
            finally:
                events.close()
        else:
            work_fn(target)


class ProcessExecutor:
    default_worker_module = __name__

    def __init__(
        self,
        directory,
        *,
        events=None,
        worker_module=None,
        observation_collector=None,
        request_normalizer=None,
    ):
        self.events = events
        self.offline = is_offline()
        self.environment_bindings = environment_bindings()
        self.run_id = getattr(getattr(events, "archive", None), "run_id", None) if events is not None else None
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.worker_module = worker_module or self.default_worker_module
        self._observation_collector = observation_collector
        self._request_normalizer = request_normalizer

    def _normalize_saved_request(self, saved):
        if self._request_normalizer is not None:
            self._request_normalizer(saved)

    def execute(self, *args, **kwargs):
        coordinator = getattr(self, "coordinator", None)
        if coordinator is not None:
            return coordinator.execute(*args, **kwargs)
        iterator = self.iterate(*args, **kwargs)
        try:
            while True:
                next(iterator)
                time.sleep(0.02)
        except StopIteration as end:
            return end.value
        finally:
            iterator.close()

    def iterate(
        self,
        execution_id,
        operator,
        method,
        args,
        *,
        timeout,
        deadline=None,
        workspace=None,
        model=None,
        trainer=None,
        kwargs=None,
        session_service=None,
        state_service=None,
        cancelled=lambda: False,
        event_context=None,
        environment=None,
    ):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Execution timeout must be finite and positive")
        token = hashlib.sha256(execution_id.encode()).hexdigest()
        directory = self.directory / token
        directory.mkdir(exist_ok=True)
        request_path = directory / "request.json"
        logical = dict(
            execution_id=execution_id,
            operator=operator,
            method=method,
            args=encode(args),
            kwargs=encode(kwargs or {}),
            workspace=workspace,
            model=model,
        )
        if trainer is not None:
            logical["trainer"] = trainer
        capture_context = event_context is None and self.run_id
        if capture_context and (not request_path.exists() or read(request_path).get("event_context")):
            from corsi.substrate.storage.run_events import event_context as current_context

            inherited = current_context.get()
            event_context = dict(
                inherited,
                run_id=self.run_id,
                execution_id=execution_id,
                call_id=inherited.get("call_id", execution_id),
                span_id=hashlib.sha256(execution_id.encode()).hexdigest()[:16],
            )
            if inherited.get("span_id"):
                event_context["parent_span_id"] = inherited["span_id"]
        if event_context is not None:
            logical["event_context"] = event_context
        logical = json.loads(json.dumps(logical, allow_nan=False))
        if state_service is not None:
            logical["run_state"] = True
        if environment:
            logical["environment"] = environment
        if request_path.exists():
            saved = read(request_path)
            self._normalize_saved_request(saved)
            # Older requests used inline base64. Compare semantic inputs without
            # rewriting the immutable historical execution request.
            for field in ("args", "kwargs"):
                if field in saved and saved[field] != logical.get(field):
                    saved[field] = encode(decode(saved[field]))
            if any(key not in saved or saved[key] != value for key, value in logical.items()):
                raise ExecutionUncertain("Execution identity conflict")
            emit("execution_reused", execution_id=execution_id)
            return self.recover(execution_id)
        emit("execution_dispatch", execution_id=execution_id, method=method)
        if os.name == "nt":
            raise RuntimeError("Pure native Windows is unsupported; run CO-RSI inside WSL2 + Docker")
        parent_read, parent_write = os.pipe()
        owner = supervisor = None
        try:
            owner = os.open(directory / "owner.lock", os.O_CREAT | os.O_RDWR, 0o600)
            if not lock_descriptor(owner, blocking=False):
                raise ExecutionUncertain("Another launcher owns the execution")
            arguments = ["supervise", str(directory), str(owner), str(parent_read), self.worker_module]
            options = dict(pass_fds=(owner, parent_read), start_new_session=True)
            ws_paths = active_pythonpath()
            publish(
                request_path,
                dict(
                    logical,
                    deadline=min(time.time() + timeout, deadline if deadline is not None else math.inf),
                    **({"pythonpath": list(ws_paths)} if ws_paths else {}),
                ),
            )
            # Dispatch owns the immutable request; release encoded duplicates.
            del logical, args, kwargs
            supervisor = subprocess.Popen(
                [sys.executable, "-m", __name__, *arguments],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env={
                    **child_environment(self.environment_bindings),
                    **(environment or {}),
                    OFFLINE_ENV: "1" if self.offline else "0",
                    "PYTHONPATH": filtered_pythonpath_value(ws_paths),
                },
                **options,
            )
            if owner is not None:
                os.close(owner)
                owner = None
            os.close(parent_read)
            parent_read = None
            while supervisor.poll() is None:
                self._collect_observations(directory)
                if cancelled():
                    (directory / "cancel").touch(exist_ok=True)
                if session_service is not None and not cancelled():
                    session_service(directory)
                if state_service is not None and not cancelled():
                    state_service(directory)
                yield None
        finally:
            os.close(parent_write)
            if owner is not None:
                os.close(owner)
            if parent_read is not None:
                os.close(parent_read)
            if supervisor is not None:
                try:
                    supervisor.wait(timeout=10)
                finally:
                    self._collect_observations(directory)
        return self.recover(execution_id)

    def _collect_observations(self, directory):
        if self._observation_collector is None:
            return
        request = directory / "request.json"
        if request.exists():
            self._observation_collector(self.events, directory, read(request).get("event_context"))

    def reconcile(self):
        """Require positive termination evidence for every previously launched call."""
        for directory in self.directory.iterdir():
            request = directory / "request.json"
            if directory.is_dir() and request.exists():
                self.recover(read(request)["execution_id"])

    @staticmethod
    def _recheck_legacy(directory, execution_id):
        owner = read(directory / "owner.json") if (directory / "owner.json").exists() else {}
        if owner.get("execution_id") != execution_id or type(owner.get("pid")) is not int:
            raise ExecutionUncertain("Legacy execution ownership cannot be reconstructed")
        scope = directory / "child-scopes"
        groups = {owner["pid"]}
        if scope.exists():
            groups.update(int(p.name) for p in scope.iterdir() if p.name.isdigit())
        # Read-only observation first: no signal is sent to historical PID values.
        proof = confirm_empty(groups, deadline=time.monotonic() + 5, terminate=False)
        if ProcessProbe().identity(owner["pid"]) is not None:
            raise ExecutionUncertain("Legacy worker identity remains ambiguous")
        proof.update(
            execution_id=execution_id,
            checked_at=time.time(),
            source="finished.json",
            historical=False,
        )
        publish(directory / "termination-recheck.json", proof, replace=True)

    def recover(self, execution_id):
        directory = self.directory / hashlib.sha256(execution_id.encode()).hexdigest()
        if not directory.exists():
            return None
        self._collect_observations(directory)
        with (directory / "owner.lock").open("a+b") as lock:
            try:
                if not lock_descriptor(lock.fileno(), blocking=False):
                    raise BlockingIOError("Lock is held")
            except BlockingIOError as exc:
                raise ExecutionUncertain("Previous execution still owns its lock") from exc
            if not (directory / "finished.json").exists():
                raise ExecutionUncertain("Execution termination is not confirmed")
            finished = read(directory / "finished.json")
            if finished["execution_id"] != execution_id:
                raise ValueError("Mismatched execution completion")
            proof = finished.get("termination")
            if proof is None:
                self._recheck_legacy(directory, execution_id)
            else:
                proof_error = "Execution termination proof is incomplete"
                if (
                    proof.get("schema_version") != 1
                    or not proof.get("confirmed")
                    or proof.get("empty_observations", 0) < 2
                ):
                    raise ExecutionUncertain(proof_error)
                if (
                    not proof.get("admission_closed")
                    or proof.get("in_flight") != 0
                    or not proof.get("direct_children_reaped")
                ):
                    raise ExecutionUncertain(proof_error)
            owner_path = directory / "owner.json"
            owner_info = read(owner_path) if owner_path.exists() else {}
            execution = dict(
                execution_id=execution_id,
                started_at=owner_info.get("started_at"),
                ended_at=finished.get("ended_at"),
                returncode=finished.get("returncode"),
                termination_reason=finished["status"],
                method=read(directory / "request.json")["method"],
            )
            if finished["execution_id"] != execution_id:
                raise ValueError("Mismatched execution completion")
            try:
                from corsi.substrate.sandbox.client import reconcile_scopes

                execution_artifacts = []
                audits = reconcile_scopes(
                    directory / "sandbox-scopes",
                    archive=getattr(self.events, "archive", None) if self.events is not None else None,
                    execution_artifacts=execution_artifacts,
                )
            except Exception as exc:
                raise ExecutionUncertain("Sandbox resource cleanup or evidence recovery is not confirmed") from exc
            if (directory / "result.json").exists() and finished["status"] in (
                "completed",
                "scheduler_exited",
                "cancelled",
            ):
                result = read(directory / "result.json")
                if result["execution_id"] != execution_id:
                    raise ValueError("Mismatched execution result")
                # Result publication/cleanup can finish after the deadline. The
                # method must have returned in time, even if the supervisor was
                # delayed and observed an already-exited Worker.
                request = read(directory / "request.json")
                deadline = request.get("deadline")
                if type(deadline) not in (int, float) or not math.isfinite(deadline):
                    raise ExecutionUncertain("Saved execution deadline is invalid")
                returned_at = result.get("ended_at")
                returned_on_time = (
                    type(returned_at) in (int, float) and math.isfinite(returned_at) and returned_at <= deadline
                )
                if result["status"] == "completed" and not returned_on_time:
                    result = dict(
                        result,
                        status="failed",
                        reason="Adapter exceeded its time limit",
                        fatal=True,
                        retryable=False,
                    )
                emit(
                    "execution_observed",
                    execution_id=execution_id,
                    status=result["status"],
                    **{k: v for k, v in execution.items() if k != "execution_id"},
                )
                return dict(
                    result,
                    execution=execution,
                    **({"sandbox_audits": audits} if audits else {}),
                    **({"sandbox_artifacts": execution_artifacts} if execution_artifacts else {}),
                )
            emit(
                "execution_observed",
                execution_id=execution_id,
                status="failed",
                reason=finished["status"],
            )
            recoverable_exit = finished["status"] == "scheduler_exited" or (
                finished["status"] == "failed"
                and not (directory / "result.json").exists()
                and (directory / "crash-retry.json").is_file()
            )
            return dict(
                execution=execution,
                **({"sandbox_audits": audits} if audits else {}),
                **({"sandbox_artifacts": execution_artifacts} if execution_artifacts else {}),
                execution_id=execution_id,
                status="failed",
                reason=finished["status"],
                fatal=execution["method"] == "grade" and finished["status"] == "timeout",
                retryable=recoverable_exit and read(directory / "request.json")["operator"].get("retry_safe", False),
                cancelled=finished["status"] == "cancelled",
            )


if __name__ == "__main__":
    if sys.argv[1] == "worker":
        run_worker_entrypoint(_work)
    else:
        sink = AppendLog(Path(sys.argv[2]) / "supervisor.log", secrets_from())
        try:
            with redirect_stdout(sink), redirect_stderr(sink):
                try:
                    worker_entry = sys.argv[5] if len(sys.argv) > 5 else None
                    _supervise(sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), worker_entry)
                except BaseException:
                    sink.write(traceback.format_exc())
                    raise
        finally:
            sink.close()
