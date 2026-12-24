# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run-scoped SDK loggers with append-only, best-effort diagnostic output."""

import json
import logging
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path

from corsi.substrate.storage._archive_storage import redact
from corsi.substrate.storage.run_events import append_current
from corsi.substrate.storage.run_events import emergency as _emergency
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

_current = ContextVar("corsi_run_log", default=None)


class AppendLog:
    """A failed diagnostic sink discards further output without affecting work."""

    def __init__(self, path, secrets=()):
        self.path = Path(path)
        self.secrets = secrets
        self.stream = None
        self.failed = False

    def mark_failed(self):
        if self.failed:
            return False
        self.failed = True
        return _emergency("corsi: diagnostic log unavailable; continuing without this log\n")

    def write(self, text):
        if self.failed:
            return len(text)
        try:
            if self.stream is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                # Separate a previous incomplete tail without rewriting its bytes.
                with self.path.open("a+b") as existing:
                    if existing.tell():
                        existing.seek(-1, 2)
                        if existing.read(1) != b"\n":
                            existing.write(b"\n")
                self.stream = self.path.open("a", encoding="utf-8", errors="backslashreplace")
            self.stream.write(redact_text(text, self.secrets))
            self.stream.flush()
        except Exception:
            self.mark_failed()
        return len(text)

    def flush(self):
        if self.stream is not None and not self.failed:
            try:
                self.stream.flush()
            except Exception:
                self.mark_failed()

    def close(self):
        if self.stream is not None:
            try:
                self.stream.close()
            except Exception:
                self.mark_failed()


def progress_logger(name, stream, *, terminator="\n"):
    """Emit command progress to its designated stream without changing root logging."""
    logger = logging.Logger(name, level=logging.INFO)
    handler = logging.StreamHandler(stream)
    handler.terminator = terminator
    logger.addHandler(handler)
    return logger


def _handle_handler_error(handler, _record):
    handler.stream.mark_failed()


class DiagnosticHandler(logging.StreamHandler):
    handleError = _handle_handler_error


@contextmanager
def run_log_scope(directory, run_id, *, config=None):
    directory = Path(directory).resolve()
    old = _current.get()
    if old is not None and old[0] == (directory, run_id):
        yield
        return
    sink = AppendLog(directory / "logs/runtime.log", secrets_from(config))
    handler = DiagnosticHandler(sink)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = None
    token = None
    options = dict((config or {}).get("observability", {}))
    log_level = options.pop("log_level", "INFO")
    try:
        try:
            from openjiuwen.core.common.logging.default.default_impl import DefaultLogger

            logger = DefaultLogger(
                "corsi.runtime." + uuid.uuid4().hex,
                dict(output=[], level=log_level, propagate=False, log_file=str(sink.path)),
            )
            logger.add_handler(handler)
        except ImportError:
            # Fall back to a standalone stdlib Logger to avoid leaking loggerDict entries.
            logger = logging.Logger("corsi.runtime." + uuid.uuid4().hex)
            logger.propagate = False
            logger.setLevel(getattr(logging, log_level))
            logger.addHandler(handler)
        except Exception:
            sink.mark_failed()
        token = _current.set(((directory, run_id), logger, sink.secrets, getattr(logging, log_level)))
        emit("run_entered")
        try:
            yield
        except BaseException as exc:
            emit("run_error", level="ERROR", message=f"{type(exc).__name__}: {exc}")
            raise
        finally:
            emit("run_left")
    finally:
        if token is not None:
            _current.reset(token)
        if logger is not None:
            try:
                if hasattr(logger, "remove_handler"):
                    logger.remove_handler(handler)
                else:
                    logger.removeHandler(handler)
            except Exception:
                sink.mark_failed()
        sink.close()
        handler.close()


def emit(event, *, level="INFO", message="", **context):
    append_current(event, level=level, message=message, **context)
    log_diagnostic(event, level=level, message=message, **context)


def log_diagnostic(event, *, level="INFO", message="", **context):
    """Write runtime diagnostics without publishing an observation."""
    current = _current.get()
    if current is None:
        return
    try:
        value = dict(
            time=datetime.now(UTC).isoformat(),
            level=level,
            source="corsi",
            event=event,
            message=message,
            **context,
        )
        value["run_id"] = current[0][1]
        if current[1] is None or getattr(logging, level) < current[3]:
            return
        current[1].log(
            getattr(logging, level),
            json.dumps(redact(value, current[2]), ensure_ascii=False, default=str),
        )
    except Exception:
        _emergency()
        return


def logged_run(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with run_log_scope(
            self.archive.directory,
            self.archive.run_id,
            config=dict(self.config, observability=getattr(self, "observation_options", {})),
        ):
            emit("operation_entered", operation=method.__name__)
            result = method(self, *args, **kwargs)
            emit("operation_completed", operation=method.__name__)
            return result

    return wrapped


@contextmanager
def worker_sdk_logging(directory, request):
    """Only framework-owned worker processes may change global SDK routing."""
    sink = AppendLog(Path(directory) / "sdk.log", secrets_from(request))
    handler = DiagnosticHandler(sink)
    handler.setFormatter(logging.Formatter("%(asctime)s | %(name)s | %(levelname)s | %(message)s"))
    root = logging.getLogger()
    try:
        try:
            from openjiuwen.core.common.logging.log_config import configure_log_config
        except ImportError:
            configure_log_config = None
        if configure_log_config is not None:
            try:
                configure_log_config(
                    dict(
                        backend="default",
                        output=[],
                        interface_output=[],
                        performance_output=[],
                        log_path=str(Path(directory).resolve()),
                    )
                )
            except Exception:
                sink.mark_failed()
        root.addHandler(handler)
        yield
    finally:
        root.removeHandler(handler)
        sink.close()
        handler.close()
