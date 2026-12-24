# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Readonly log isolation, append behavior and non-fatal diagnostics."""

import io
import json
import logging
import sys
from types import SimpleNamespace

import pytest

from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from
from corsi.substrate.telemetry.runtime_logging import (
    AppendLog,
    DiagnosticHandler,
    emit,
    run_log_scope,
)

pytestmark = pytest.mark.unit


def lines(directory):
    return [json.loads(line) for line in (directory / "logs/runtime.log").read_text().splitlines()]


def test_nested_and_interleaved_runs_preserve_host_handlers(tmp_path):
    try:
        from openjiuwen.core.common.logging.log_config import get_log_config_snapshot
    except ImportError:
        get_log_config_snapshot = None

    snapshot = get_log_config_snapshot() if get_log_config_snapshot is not None else None
    output = io.StringIO()
    host = logging.getLogger("host-logging-test")
    handler = logging.StreamHandler(output)
    host.addHandler(handler)
    host.setLevel(logging.INFO)
    a, b = tmp_path / "a", tmp_path / "b"
    try:
        with run_log_scope(a, "a"):
            emit("one")
            with run_log_scope(a, "a"):
                emit("nested")
            with run_log_scope(b, "b"):
                emit("other")
            emit("back")
        with run_log_scope(a, "a"):
            emit("resumed")
        host.info("host untouched")
        assert host.handlers == [handler]
        if get_log_config_snapshot is not None:
            assert get_log_config_snapshot() == snapshot
        assert output.getvalue() == "host untouched\n"
        events = [line["event"] for line in lines(a)]
        assert events.count("run_entered") == 2
        assert events.count("nested") == 1 and "other" not in events
        assert all(line["run_id"] == "a" for line in lines(a))
        assert [line["event"] for line in lines(b)] == ["run_entered", "other", "run_left"]
        runtime_loggers = [
            logger
            for name, logger in logging.Logger.manager.loggerDict.items()
            if name.startswith("corsi.runtime.") and isinstance(logger, logging.Logger)
        ]
        for logger in runtime_loggers:
            assert not any(isinstance(handler, DiagnosticHandler) for handler in logger.handlers)
    finally:
        host.removeHandler(handler)


def test_context_fields_and_exceptions_redacted(tmp_path, monkeypatch):
    secret = "example-credential-123"
    monkeypatch.setenv("TEST_API_KEY", secret)
    with pytest.raises(ValueError):
        with run_log_scope(tmp_path, "run"):
            emit(
                "message",
                message=f"api_key={secret}",
                password="unregistered-value",
                input_tokens=17,
                details={"authorization": "not-in-env"},
            )
            raise ValueError(secret)
    raw = (tmp_path / "logs/runtime.log").read_text()
    assert secret not in raw and "unregistered-value" not in raw and "not-in-env" not in raw
    event = next(item for item in lines(tmp_path) if item["event"] == "message")
    assert event["input_tokens"] == 17 and event["password"] == "[REDACTED]"
    assert any(item["event"] == "run_error" for item in lines(tmp_path))


def test_sink_failure_never_retries_business(tmp_path):
    for failure in ("open", "write", "flush", "close"):
        path = tmp_path / f"{failure}.log"
        sink = AppendLog(path)
        if failure == "open":
            path.mkdir()
        else:

            class Broken:
                @staticmethod
                def write(text, _f=failure):
                    if _f == "write":
                        raise OSError("disk")

                @staticmethod
                def flush(_f=failure):
                    if _f == "flush":
                        raise OSError("disk")

                @staticmethod
                def close(_f=failure):
                    if _f == "close":
                        raise OSError("disk")

            sink.stream = Broken()
        sink.write("once\n")
        sink.flush()
        sink.close()
        assert sink.failed
        sink.write("again\n")


def test_sink_failure_reports_only_once_even_if_stderr_is_unavailable(tmp_path, monkeypatch):
    path = tmp_path / "runtime.log"
    path.mkdir()
    notices = []

    def unavailable(message):
        notices.append(message)
        raise BrokenPipeError

    monkeypatch.setattr(sys, "__stderr__", SimpleNamespace(write=unavailable))
    sink = AppendLog(path)
    assert sink.write("private diagnostic") == len("private diagnostic")
    assert sink.write("second") == len("second")
    sink.close()
    assert sink.failed and len(notices) == 1 and "private diagnostic" not in notices[0]


def test_partial_tail_and_cwd_change(tmp_path, monkeypatch):
    path = tmp_path / "run/logs/runtime.log"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old incomplete")
    with run_log_scope(path.parents[1], "run"):
        monkeypatch.chdir(tmp_path)
        emit("continued")
    raw = path.read_bytes()
    assert raw.startswith(b"old incomplete\n{")
    assert b"continued" in raw


def test_known_credentials_and_url_redaction(monkeypatch):
    monkeypatch.setenv("TEST_PASSWORD", 'quoted-"-value')
    secrets = secrets_from({"nested": {"api_key": "test-key-value"}})
    text = json.dumps({"message": 'quoted-"-value test-key-value https://user:pass@host/x'})
    cleaned = redact_text(text, secrets)
    assert "test-key-value" not in cleaned and "quoted-" not in cleaned and "user:pass" not in cleaned
    assert json.loads(cleaned)["message"].endswith("https://[REDACTED]@host/x")


def test_sdk_serialized_nested_credentials_are_redacted():
    value = {
        "nested": {"api_key": "unknown-api-value", "authorization": "Bearer unknown-auth"},
        "input_tokens": 10,
    }
    cleaned = json.loads(redact_text(json.dumps(value), ()))
    assert cleaned == {
        "nested": {"api_key": "[REDACTED]", "authorization": "[REDACTED]"},
        "input_tokens": 10,
    }


def test_multiline_secret_across_arbitrary_chunks():
    from corsi.substrate.telemetry.log_redaction import SecretStream

    secret = "first-private-line\nsecond-private-line"
    text = "prefix " + secret + " suffix\n"
    for chunk_size in (1, 3, 17, 1024):
        stream = SecretStream((secret,))
        output = "".join(stream.feed(text[i : i + chunk_size]) for i in range(0, len(text), chunk_size))
        output += stream.feed("", final=True)
        assert output == "prefix [REDACTED] suffix\n"


def test_hyphenated_config_credential_is_collected():
    values = secrets_from({"provider": {"api-key": "config-only-private-value"}})
    assert redact_text("error config-only-private-value", values) == "error [REDACTED]"
