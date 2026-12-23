# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Redact and route Python command output to the run's diagnostic logs."""

import threading
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from types import SimpleNamespace

from corsi.substrate.telemetry.log_redaction import SecretStream, redact_text, secrets_from
from corsi.substrate.telemetry.runtime_logging import log_diagnostic


class _Log:
    def __init__(self, stream):
        self.stream, self.secrets = stream, secrets_from()
        self.redactor = SecretStream(self.secrets)
        self.lock = threading.RLock()

    def write(self, value):
        with self.lock:
            self.stream.write(redact_text(self.redactor.feed(value), self.secrets))
            self.stream.flush()
        return len(value)

    def progress(self, value):
        # Keep trusted progress separate from a partial SDK secret in SecretStream.
        with self.lock:
            self.stream.write(redact_text(value, self.secrets))
            self.stream.flush()
        return len(value)

    def flush(self):
        self.stream.flush()

    def finish(self):
        with self.lock:
            self.stream.write(redact_text(self.redactor.feed("", final=True), self.secrets))
            self.stream.flush()


@contextmanager
def capture_runtime_output():
    stream = SimpleNamespace(
        write=lambda text: log_diagnostic("cli_diagnostic", level="WARNING", message=text) if text else None,
        flush=lambda: None,
    )
    log = _Log(stream)
    with redirect_stdout(log), redirect_stderr(log):
        try:
            yield
        finally:
            log.finish()
