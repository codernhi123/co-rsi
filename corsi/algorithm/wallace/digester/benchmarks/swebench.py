# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SWE-bench judge test-log rules and default LOG_RULES bundle."""

from __future__ import annotations

import re
from collections.abc import Sequence

from .runners import DJANGO, PYTEST, SHELL, SYMPY, UNITTEST


class SwebenchRules:
    """SWE-bench judge envelope: setup before Start Test Output, trailer after End Test Output, file-mode listings."""

    name = "swe-bench"
    _START = ">>>>> Start Test Output"
    _END = ">>>>> End Test Output"
    _DIFF_LINE = re.compile(r"^diff --git ")
    _OLD_MODE = re.compile(r"^old mode \d+\s*$")
    _NEW_MODE = re.compile(r"^new mode \d+\s*$")
    _CONTENT = re.compile(r"^(?:index |similarity |dissimilarity |rename |copy |--- |\+\+\+ |@@ |Binary |GIT binary)")
    _SETUP_FAILURE = re.compile(
        r"^(?:error: |fatal: |ERROR: |Hunk #\d+ FAILED|\d+ out of \d+ hunks? FAILED"
        r"|Timeout error: \d+ seconds exceeded)"
    )

    def applies(self, lines: Sequence[str]) -> bool:
        if any(self._START in line or self._END in line for line in lines):
            return True
        return bool(self._listing(lines))

    def test_run(self, lines: Sequence[str]) -> tuple[int, int] | None:
        start = None
        for index, line in enumerate(lines):
            if self._START in line:
                start = index
                break
        if start is None:
            return None
        end = len(lines)
        for index in range(start + 1, len(lines)):
            if self._END in lines[index]:
                end = index
                break
        return start + 1, end

    @staticmethod
    def reports(lines: Sequence[str]) -> list[tuple[int, int]]:
        return []

    def noise(self, lines: Sequence[str]) -> list[str]:
        kinds = [""] * len(lines)
        for index in self._listing(lines):
            stop = index + 3
            kinds[index:stop] = ["lines of the file-mode listing"] * 3
        return kinds

    def important(self, line: str) -> bool:
        return bool(self._SETUP_FAILURE.match(line))

    def _listing(self, lines: Sequence[str]) -> list[int]:
        found: list[int] = []
        limit = len(lines) - 2
        for index in range(limit):
            if not self._DIFF_LINE.match(lines[index]):
                continue
            if not self._OLD_MODE.match(lines[index + 1]) or not self._NEW_MODE.match(lines[index + 2]):
                continue
            has_content = index + 3 < len(lines) and bool(self._CONTENT.match(lines[index + 3]))
            if not has_content:
                found.append(index)
        return found


SWEBENCH = SwebenchRules()
LOG_RULES = (SWEBENCH, PYTEST, UNITTEST, DJANGO, SYMPY, SHELL)
