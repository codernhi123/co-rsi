# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SDK output and pipe draining exercised with actual supervised processes."""

import hashlib
import logging
import os
import sys

from corsi.kernel.dispatch.worker import ProcessExecutor

SPEC = dict(module=__name__, name="LogProducer")


def execution_dir(tmp_path, identity="call"):
    return tmp_path / "executions" / hashlib.sha256(identity.encode()).hexdigest()


def test_sdk_and_raw_output_are_redacted_and_recoverable(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_API_KEY", "fake-private-token-xyz")
    executor = ProcessExecutor(tmp_path / "executions")
    result = executor.execute("call", SPEC, "output", [], timeout=10)
    directory = execution_dir(tmp_path)
    sdk = (directory / "sdk.log").read_text()
    worker = (directory / "worker.log").read_text()
    assert "SDK marker" not in worker
    assert "SDK marker" in sdk and "SDK exception marker" in sdk
    assert "ValueError: [REDACTED]" in sdk
    assert "undeclared-test-credential" not in sdk
    assert "split [REDACTED]" in worker and "stderr marker [REDACTED]" in worker
    assert "fake-private-token-xyz" not in sdk + worker
    assert result["execution"]["returncode"] == 0
    assert result["execution"]["ended_at"] >= result["execution"]["started_at"]
    original = (directory / "worker.log").read_bytes()
    assert executor.execute("call", SPEC, "output", [], timeout=10) == result
    assert (directory / "worker.log").read_bytes() == original


def test_unwritable_log_does_not_block_large_output(tmp_path):
    executor = ProcessExecutor(tmp_path / "executions")
    for idx, name in enumerate(("worker.log", "sdk.log", "supervisor.log")):
        directory = execution_dir(tmp_path, f"call-{idx}")
        directory.mkdir()
        (directory / name).mkdir()
        result = executor.execute(f"call-{idx}", SPEC, "output", [], timeout=15, kwargs={"count": 100})
        assert result["status"] == "completed"
        assert executor.recover(f"call-{idx}") == result


def test_business_failure_is_distinct_from_process_exit(tmp_path):
    result = ProcessExecutor(tmp_path / "executions").execute(
        "call", SPEC, "output", [], timeout=10, kwargs={"fail": True}
    )
    assert result["status"] == "failed"
    assert result["execution"]["returncode"] == 0
    assert result["execution"]["termination_reason"] == "completed"


def test_os_exit_keeps_output_and_original_end_facts(tmp_path):
    executor = ProcessExecutor(tmp_path / "executions")
    result = executor.execute("call", SPEC, "terminate", [], timeout=10)
    assert result["status"] == "failed" and result["execution"]["returncode"] == 3
    assert "flushed before exit" in (execution_dir(tmp_path) / "worker.log").read_text()
    assert executor.recover("call") == result


def test_oversized_line_is_bounded_and_subsequent_line_survives(tmp_path):
    result = ProcessExecutor(tmp_path / "executions").execute("call", SPEC, "oversized", [], timeout=10)
    assert result["status"] == "completed"
    text = (execution_dir(tmp_path) / "worker.log").read_text()
    assert "[oversized diagnostic line omitted]" in text and "kept tail" in text
    assert len(text) < 1000


def test_multiline_private_value_is_redacted_before_line_splitting(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_PRIVATE_KEY", "private-first-line\nprivate-second-line")
    result = ProcessExecutor(tmp_path / "executions").execute("call", SPEC, "multiline", [], timeout=10)
    assert result["status"] == "completed"
    text = (execution_dir(tmp_path) / "worker.log").read_text()
    assert text == "[REDACTED]\nend marker\n"


class LogProducer:
    @staticmethod
    def output(count=1, fail=False):
        try:
            from openjiuwen.core.common.logging.manager import LogManager
        except ImportError:
            LogManager = None

        secret = os.environ.get("TEST_API_KEY", "dummy")
        if LogManager is not None:
            logger = LogManager.get_logger("corsi-test-dynamic")
        else:
            logger = logging.getLogger("corsi-test-dynamic")
            logger.setLevel(logging.INFO)
        logger.info("SDK marker %s", secret)
        logger.info('{"nested": {"api_key": "undeclared-test-credential"}}')
        try:
            raise ValueError(secret)
        except ValueError:
            logger.exception("SDK exception marker")
        os.write(1, ("split " + secret[:5]).encode())
        os.write(1, (secret[5:] + "\n").encode())
        sys.stderr.write("stderr marker " + secret + "\n")
        for _ in range(count):
            sys.stdout.write("x" * 4096 + "\n")  # noqa: TID251 -- exercise stdout capture
        if fail:
            raise ValueError("business failure")
        return "finished"

    @staticmethod
    def multiline():
        secret = os.environ["TEST_PRIVATE_KEY"]
        for chunk in secret:
            os.write(1, chunk.encode())
        os.write(1, b"\nend marker\n")
        return True

    @staticmethod
    def terminate():
        sys.stdout.write("flushed before exit\n")  # noqa: TID251 -- exercise stdout capture
        sys.stdout.flush()
        os._exit(3)

    @staticmethod
    def oversized():
        os.write(1, b"x" * 200000 + b"\nkept tail\n")
        return True
