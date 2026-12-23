# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Interactive TTY progress renderer for CO-RSI CLI runs."""

from corsi.report.progress import OPERATORS, ROLES, STAGES, failure_reason, http_failure
from corsi.report.progress import Progress as _ReportProgress


class TerminalProgress(_ReportProgress):
    """Render run progress onto an interactive terminal stderr stream."""

    def say(self, message, *, evaluation=None):
        if self.closed:
            return
        self._write(self.sink, message + "\n")
        if self.tty and evaluation is not None:
            if self.inline is not None and self.inline != evaluation:
                self._write(self.console, "\n")
            self.inline = evaluation
            self._write(self.console, "\r\x1b[2K" + message)
        else:
            if self.inline is not None:
                self._write(self.console, "\n")
                self.inline = None
            self._write(self.console, message + "\n")


Progress = TerminalProgress

__all__ = [
    "OPERATORS",
    "Progress",
    "ROLES",
    "STAGES",
    "TerminalProgress",
    "failure_reason",
    "http_failure",
]
