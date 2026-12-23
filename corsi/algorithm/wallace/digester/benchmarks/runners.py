# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Log rules for test runners (pytest, unittest, Django, sympy) and generic shell output."""

from __future__ import annotations

import re
from collections.abc import Sequence

_PYTHON_FAILURE = re.compile(r"^(?:Traceback \(most recent call last\)|(?:[\w.]+\.)?\w*(?:Error|Exception)(?::|$))")
_FRAME = re.compile(r'^\s+File ".+", line \d+(?:, in .+)?\s*$')
_MAX_BLOCK_FRAMES = 40
_MIN_COPIES = 3


def _is_rule(line: str, char: str) -> bool:
    stripped = line.rstrip()
    return len(stripped) >= 10 and stripped == char * len(stripped)


def repeated_frames(lines: Sequence[str]) -> list[tuple[int, int, int, int]]:
    """Return ``(begin, end, copies, frames)`` for repeated traceback frame blocks."""
    runs: list[tuple[int, int, int, int]] = []
    index = 0
    count = len(lines)
    while index < count:
        if not _FRAME.match(lines[index]):
            index += 1
            continue
        spans: list[tuple[int, int]] = []
        while index < count and _FRAME.match(lines[index]):
            end = index + 1
            while end < count and lines[end].startswith("  ") and not _FRAME.match(lines[end]):
                end += 1
            spans.append((index, end))
            index = end
        runs.extend(_repeats(lines, spans))
    return runs


def _repeats(lines: Sequence[str], spans: list[tuple[int, int]]) -> list[tuple[int, int, int, int]]:
    keys = [tuple(lines[begin:end]) for begin, end in spans]
    runs: list[tuple[int, int, int, int]] = []
    at = 0
    total = len(keys)
    while at + _MIN_COPIES <= total:
        best_copies = 0
        best_size = 0
        for size in range(1, _MAX_BLOCK_FRAMES + 1):
            if at + _MIN_COPIES * size > total:
                break
            stop = at + size
            block = keys[at:stop]
            copies = 1
            while True:
                seg_start = at + copies * size
                seg_end = seg_start + size
                if keys[seg_start:seg_end] != block:
                    break
                copies += 1
            if copies >= _MIN_COPIES and copies * size > best_copies * best_size:
                best_copies = copies
                best_size = size
        if best_size:
            first_drop = spans[at + best_size][0]
            last_drop = spans[at + (best_copies - 1) * best_size][0]
            runs.append((first_drop, last_drop, best_copies - 2, best_size))
            at += best_copies * best_size
        else:
            at += 1
    return runs


class PytestRules:
    """pytest (including tox-wrapped runs): reports, noise sections, header, passing lines."""

    name = "pytest"
    _HEADING = re.compile(r"^=+ (.+?) =+\s*$")
    _START = re.compile(r"^=+ test session starts =+\s*$")
    _CLOSING = re.compile(r" in \d+(?:\.\d+)? ?s(?:econds)?(?: \([\d:]+\))?$")
    _QUIET_VERDICT = re.compile(
        r"^(?:\d+ (?:passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?)\b.*|no tests ran) "
        r"in \d+(?:\.\d+)? ?s(?:econds)?(?: \([\d:]+\))?\s*$"
    )
    _PASSING = re.compile(r"^(?:PASSED|XPASS) \S|^\S+::\S.* (?:PASSED|XPASS(?: \(.*\))?)(?: +\[ *\d+%\])?\s*$")
    _HEADER_LINE = re.compile(
        r"^(?:platform \S+ -- Python |cachedir: |hypothesis profile |rootdir: |configfile: |inifile: |testpaths: "
        r"|plugins: |collecting \.\.\.|collected \d+ items?\b)"
    )
    _COLLECTED = re.compile(r"^(?:collecting \.\.\.|collected \d+ items?\b)")
    _FAILURE_SECTIONS = ("FAILURES", "ERRORS")
    _SUMMARY = "short test summary info"
    _NOISE_SECTION = re.compile(r"(?i)^(?:PASSES|warnings summary|slowest(?: \d+)? durations)$")
    _KNOWN_SECTION = re.compile(
        r"(?i)^(?:FAILURES|ERRORS|PASSES|warnings summary|slowest(?: \d+)? durations|short test summary info)$"
    )
    _WARNING_LINE = re.compile(r"^(?:$|\s|\S+:\d+$|\S.*: \d+ warnings?$|-- Docs: |\S+::\S+$|None$)")
    _DURATION_LINE = re.compile(r"^(?:$|\d+(?:\.\d+)?s (?:setup|call|teardown) |\(\d+ durations < )")
    _IMPORTANT = re.compile(r"^(?:E {2,}\S|(?:FAILED|ERROR) \S|!{3,} .* !{3,}$)")

    def applies(self, lines: Sequence[str]) -> bool:
        passing = 0
        for line in lines:
            if line.startswith("=") and self._is_pytest_heading(line):
                return True
            if self._QUIET_VERDICT.match(line):
                return True
            if self._PASSING.match(line):
                passing += 1
                if passing >= 3:
                    return True
        return False

    @staticmethod
    def test_run(lines: Sequence[str]) -> tuple[int, int] | None:
        return None

    def reports(self, lines: Sequence[str]) -> list[tuple[int, int]]:
        return [(begin, end) for name, begin, end in self._sections(lines) if name in self._FAILURE_SECTIONS]

    def noise(self, lines: Sequence[str]) -> list[str]:
        kinds = [""] * len(lines)
        for index, line in enumerate(lines):
            if self._PASSING.match(line):
                kinds[index] = "passing-test lines"
            elif self._HEADER_LINE.match(line) or self._START.match(line):
                kinds[index] = "lines of the pytest header"
            if self._START.match(line):
                self._mark_header(lines, index, kinds)
        for name, begin, end in self._sections(lines):
            if not self._NOISE_SECTION.match(name):
                continue
            kind = f'lines of the pytest section "{name}"'
            kinds[begin] = kind
            for index in range(begin + 1, end):
                if not self._in_section(name, lines[index]):
                    break
                kinds[index] = kind
        return kinds

    def important(self, line: str) -> bool:
        if self._IMPORTANT.match(line) or _PYTHON_FAILURE.match(line) or self._QUIET_VERDICT.match(line):
            return True
        match = self._HEADING.match(line) if line.startswith("=") else None
        return bool(match and self._is_closing(match.group(1)))

    def _is_pytest_heading(self, line: str) -> bool:
        match = self._HEADING.match(line)
        if match is None:
            return False
        name = match.group(1)
        return bool(self._START.match(line) or self._KNOWN_SECTION.match(name) or self._is_closing(name))

    def _is_closing(self, name: str) -> bool:
        return bool(self._CLOSING.search(name)) and not name.startswith("tests finished")

    def _sections(self, lines: Sequence[str]) -> list[tuple[str, int, int]]:
        found = self._pytest_headings(lines)
        heads: list[tuple[str, int]] = []
        depth = 0
        for position, (index, name, kind) in enumerate(found):
            ends_log = self._ends_log(found, position)
            in_report = bool(heads) and heads[-1][0] in self._FAILURE_SECTIONS
            if depth > 1 and ends_log:
                depth = 1
            if kind == "start":
                if in_report and depth == 0:
                    depth = 1
                depth += 1
                if depth == 1:
                    heads.append((name, index))
            elif kind == "closing":
                before_start = position + 1 < len(found) and found[position + 1][2] == "start"
                if depth > 1:
                    depth -= 1
                elif ends_log or before_start or not in_report:
                    heads.append((name, index))
                    depth = 0
            elif depth <= 1:
                heads.append((name, index))
        spans = []
        for position, (name, begin) in enumerate(heads):
            end = heads[position + 1][1] if position + 1 < len(heads) else len(lines)
            spans.append((name, begin, end))
        return spans

    def _pytest_headings(self, lines: Sequence[str]) -> list[tuple[int, str, str]]:
        found: list[tuple[int, str, str]] = []
        for index, line in enumerate(lines):
            match = self._HEADING.match(line) if line.startswith("=") else None
            if match is None or not self._is_pytest_heading(line):
                continue
            name = match.group(1)
            if self._START.match(line):
                kind = "start"
            elif self._is_closing(name):
                kind = "closing"
            else:
                kind = "section"
            found.append((index, name, kind))
        return found

    def _ends_log(self, found: list[tuple[int, str, str]], position: int) -> bool:
        closing = position + 1 if found[position][1].lower() == self._SUMMARY else position
        return closing == len(found) - 1 and found[closing][2] == "closing"

    def _mark_header(self, lines: Sequence[str], start: int, kinds: list[str]) -> None:
        limit = min(start + 80, len(lines))
        for index in range(start + 1, limit):
            if self._COLLECTED.match(lines[index]):
                fill_start = start + 1
                fill_end = index + 1
                kinds[fill_start:fill_end] = ["lines of the pytest header"] * (index - start)
                return

    def _in_section(self, name: str, line: str) -> bool:
        if line == "--":
            return False
        if name.lower() == "warnings summary":
            return bool(self._WARNING_LINE.match(line))
        if name.lower().startswith("slowest"):
            return bool(self._DURATION_LINE.match(line))
        return True


class UnittestRules:
    """unittest and Django runtests: FAIL/ERROR reports, verdict, passing lines."""

    name = "unittest"
    _RAN = re.compile(r"^Ran \d+ tests? in [\d.]+s\s*$")
    _VERDICT = re.compile(r"^(?:OK|FAILED|NO TESTS RAN)(?: \(.*\))?\s*$")
    _PASSING = re.compile(r" \.\.\. ok\s*$")
    _NAME = re.compile(r"^\w+ \([\w.]+\)\s*$")
    _REPORT = re.compile(r"^(?:FAIL|ERROR): ")
    _RULE_WIDTH = 70

    def applies(self, lines: Sequence[str]) -> bool:
        passing = 0
        for index, line in enumerate(lines):
            if self._RAN.match(line):
                return True
            if index and self._REPORT.match(line) and _is_rule(lines[index - 1], "="):
                return True
            if self._PASSING.search(line):
                passing += 1
                if passing >= 3:
                    return True
        return False

    @staticmethod
    def test_run(lines: Sequence[str]) -> tuple[int, int] | None:
        return None

    def reports(self, lines: Sequence[str]) -> list[tuple[int, int]]:
        spans: list[tuple[int, int]] = []
        for index, line in enumerate(lines):
            if index and self._REPORT.match(line) and _is_rule(lines[index - 1], "="):
                end = index + 1
                while end < len(lines) and not self._ends_report(lines, end):
                    if _is_rule(lines[end], "-") and end + 1 < len(lines) and self._RAN.match(lines[end + 1]):
                        break
                    end += 1
                spans.append((index - 1, end))
        return spans

    def noise(self, lines: Sequence[str]) -> list[str]:
        kinds = [""] * len(lines)
        for index, line in enumerate(lines):
            if self._PASSING.search(line):
                kinds[index] = "passing-test lines"
                if index and self._NAME.match(lines[index - 1]):
                    kinds[index - 1] = "passing-test lines"
        return kinds

    def important(self, line: str) -> bool:
        if self._RAN.match(line) or self._VERDICT.match(line):
            return True
        return bool(self._REPORT.match(line) or _PYTHON_FAILURE.match(line))

    def _ends_report(self, lines: Sequence[str], at: int) -> bool:
        rule = lines[at].rstrip()
        if not _is_rule(rule, "="):
            return False
        if len(rule) == self._RULE_WIDTH:
            return True
        return at + 1 < len(lines) and bool(self._REPORT.match(lines[at + 1]))


class DjangoRules:
    """Django test-database setup and migration noise."""

    name = "django"
    _SETUP = re.compile(
        r"^\s*(?:(?:Creating|Destroying|Cloning) test database for alias .*|Creating table \w+|Applying [\w.]+\.\.\. OK"
        r"|Synchroniz(?:e|ing) .*|Running deferred SQL\.\.\.|Running migrations:|Operations to perform:"
        r"|Creating tables\.\.\.|Apply all migrations: .*|Testing against Django installed in .*"
        r"|System check identified no issues \(\d+ silenced\)\.|Importing application \w+"
        r"|Skipping setup of unused database\(s\): .*|Found \d+ test\(s\)\.|Adding (?:permission|content type) .*)\s*$"
    )

    def applies(self, lines: Sequence[str]) -> bool:
        return any(self._SETUP.match(line) for line in lines)

    @staticmethod
    def test_run(lines: Sequence[str]) -> tuple[int, int] | None:
        return None

    @staticmethod
    def reports(lines: Sequence[str]) -> list[tuple[int, int]]:
        return []

    def noise(self, lines: Sequence[str]) -> list[str]:
        return ["lines of Django's test-database setup" if self._SETUP.match(line) else "" for line in lines]

    @staticmethod
    def important(line: str) -> bool:
        return False


class SympyRules:
    """sympy bin/test rules."""

    name = "sympy"
    _START = re.compile(r"^=+ test process starts =+\s*$")
    _FINISHED = re.compile(r"^=* ?tests finished: ")
    _FINISHED_WRAPPED = re.compile(r"^in \d+(?:\.\d+)? seconds\s*$")
    _NOT_COMMIT = re.compile(r"^DO \*NOT\* COMMIT!")
    _REPORT_HEADING = re.compile(r"^_* \S+\.py:\S+ _*\s*$")
    _HEADER_LINE = re.compile(r"^(?:executable|architecture|cache|ground types|numpy|random seed|hash randomization): ")
    _PASSING = re.compile(r"^test_\w+ (?:ok|f)\s*(?:\[OK\])?\s*$")
    _FAILED_FILE = re.compile(r"\[FAIL\]\s*$")

    def applies(self, lines: Sequence[str]) -> bool:
        for line in lines:
            if self._START.match(line) or self._FINISHED.match(line):
                return True
            if line.startswith("_") and self._REPORT_HEADING.match(line):
                return True
        return False

    @staticmethod
    def test_run(lines: Sequence[str]) -> tuple[int, int] | None:
        return None

    def reports(self, lines: Sequence[str]) -> list[tuple[int, int]]:
        spans: list[tuple[int, int]] = []
        for index, line in enumerate(lines):
            if self._REPORT_HEADING.match(line):
                begin = index - 1 if index and _is_rule(lines[index - 1], "_") else index
                end = index + 1
                while end < len(lines) and not self._FINISHED.match(lines[end]):
                    follows = end + 1 < len(lines) and self._REPORT_HEADING.match(lines[end + 1])
                    if _is_rule(lines[end], "_") and follows:
                        break
                    end += 1
                spans.append((begin, end))
        return spans

    def noise(self, lines: Sequence[str]) -> list[str]:
        kinds = [""] * len(lines)
        for index, line in enumerate(lines):
            if self._PASSING.match(line):
                kinds[index] = "passing-test lines"
            elif self._START.match(line) or self._HEADER_LINE.match(line):
                kinds[index] = "lines of the sympy header"
        return kinds

    def important(self, line: str) -> bool:
        if self._FINISHED.match(line) or self._FINISHED_WRAPPED.match(line) or self._NOT_COMMIT.match(line):
            return True
        return bool(self._FAILED_FILE.search(line) or _PYTHON_FAILURE.match(line))


class ShellRules:
    """Generic shell output rules: pip installs, known import warnings, repeated traceback frames."""

    name = "shell"
    _ERROR = re.compile(
        r"^(?:E: |ERROR: |(?:error|fatal): |curl: \(\d+\)|\S+:\d+(?::\d+)?: (?:fatal )?error: )|: command not found$"
    )
    _PIP_REQUIREMENT = r"[A-Za-z0-9](?:[\w.-]*[A-Za-z0-9])?(?:\[[^\]\s]*\])?(?:[<>=!~]=?[^\s;]*)?(?: ?@ ?\S+)?"
    _PIP_FILE = r"(?:\S+://\S+|\S+\.(?:whl(?:\.metadata)?|tar\.\w+|tgz|zip|egg))"
    _INSTALL = re.compile(
        rf"^\s*(?:Obtaining (?:(?:dependency information for )?\S+ from )?\S+://\S+(?: \(.*\))?"
        rf"|Collecting (?:\S+://\S+|{_PIP_REQUIREMENT})(?:;[^(]*)?(?: \(from .*\))?"
        rf"|(?:Downloading|Using cached) {_PIP_FILE}(?: \(.*\))?"
        r"|Requirement already satisfied: \S.*"
        r"|Installing collected packages: \S.*|Successfully (?:built|installed|uninstalled|downloaded) \S.*"
        r"|Attempting uninstall: \S+|Found existing installation: \S+ \S+|Uninstalling \S+-\d\S*:"
        r"|Building wheels for collected packages: \S.*|Building wheel for \S+ \(\S+\).*"
        r"|Created wheel for \S+: filename=\S.*|Stored in directory: /\S*"
        r"|Running setup\.py (?:develop|install) for \S+(?:: .*| \.\.\. .*)?"
        r"|(?:Preparing (?:editable )?metadata|Installing build dependencies|Checking if build backend supports \S+"
        r"|Getting requirements to build \S+|Building editable for \S+)(?: \(.*\))?"
        r": (?:started|finished with status 'done')"
        r"|WARNING: Running pip as the 'root' user.*|DEPRECATION: Legacy editable install.*)\s*$"
    )
    _KNOWN_WARNING = re.compile(
        r"^(\s*)\S+:\d+: \w*Warning: (?:Using or importing the ABCs from 'collections'"
        r"|distutils Version classes are deprecated|Deprecated call to .pkg_resources\.declare_namespace"
        r"|pkg_resources is deprecated as an API)"
    )
    _NAMESPACE_MESSAGE = re.compile(r"^\s*Implementing implicit namespace packages \(as specified in PEP 420\)")

    @staticmethod
    def applies(lines: Sequence[str]) -> bool:
        return True

    @staticmethod
    def test_run(lines: Sequence[str]) -> tuple[int, int] | None:
        return None

    @staticmethod
    def reports(lines: Sequence[str]) -> list[tuple[int, int]]:
        return []

    def noise(self, lines: Sequence[str]) -> list[str]:
        kinds = ["lines of package installs" if self._INSTALL.match(line) else "" for line in lines]
        for index, line in enumerate(lines):
            match = self._KNOWN_WARNING.match(line)
            if match is not None:
                self._mark_warning(lines, index, match.group(1), kinds)
        for begin, end, copies, frames in repeated_frames(lines):
            c_word = "copy" if copies == 1 else "copies"
            f_word = "frame" if frames == 1 else "frames"
            kind = f"lines of repeated traceback frames ({copies} {c_word} of a block of {frames} {f_word})"
            kinds[begin:end] = [kind] * (end - begin)
        return kinds

    def important(self, line: str) -> bool:
        return bool(self._ERROR.search(line))

    def _mark_warning(self, lines: Sequence[str], index: int, indent: str, kinds: list[str]) -> None:
        kind = "lines of known import-time warnings"
        kinds[index] = kind
        following = index + 1
        if following < len(lines) and self._NAMESPACE_MESSAGE.match(lines[following]):
            kinds[following] = kind
            following += 1
        if following < len(lines) and lines[following].startswith(indent + "  "):
            if not self._KNOWN_WARNING.match(lines[following]) and not _FRAME.match(lines[following]):
                kinds[following] = kind


PYTEST = PytestRules()
UNITTEST = UnittestRules()
DJANGO = DjangoRules()
SYMPY = SympyRules()
SHELL = ShellRules()
