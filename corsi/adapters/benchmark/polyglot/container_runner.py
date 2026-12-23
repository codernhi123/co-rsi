"""Trusted entrypoint sent as python3 -I -B -c inside the disposable grader only."""

import ctypes
import json
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from xml.etree import ElementTree

# Run the suite in a child. Never relay compiler, test or candidate output to the host.
PYTHON_SUITE = """
import os, sys, unittest
def check():
    proof = sys.stdin.buffer.read()
    # Keep the receipt separate from buffered or exit-time output from the suite.
    receipt = os.dup(1)
    os.dup2(2, 1)
    finish = os.write
    sys.path.insert(0, '/work')
    suite = unittest.defaultTestLoader.discover('/work', pattern='*_test.py')
    count = suite.countTestCases()
    result = unittest.TextTestRunner(verbosity=0).run(suite)
    if not count or result.testsRun != count or result.skipped or not result.wasSuccessful():
        raise SystemExit(1)
    finish(receipt, proof)
check()
"""


def commands(language, tests):
    if language == "python":
        return [(["python3", "-I", "-B", "-c", PYTHON_SUITE], None)]
    if language == "go":
        return [(["go", "test", "-count=1", "."], rb"(?m)^ok[ \t]+[^\s]+[ \t]+[0-9.]+s\s*$")]
    if language == "cpp":
        sources = sorted(str(p) for p in Path().glob("*.cpp"))
        compile_cmd = [
            "g++",
            "-std=c++17",
            "-pthread",
            "-DEXERCISM_RUN_ALL_TESTS",
            "-DCATCH_CONFIG_NO_POSIX_SIGNALS",
            "-I.",
            *sources,
            "test/tests-main.cpp",
            "-o",
            "./suite",
        ]
        return [(compile_cmd, None), (["./suite", "--reporter", "xml", "--out", ".catch.xml"], None)]
    if language == "java":
        javac = ["javac", "-proc:none", "-encoding", "UTF-8", "-cp", "/opt/java/*", "-d", "."]
        launcher = [
            "java",
            "-XX:ActiveProcessorCount=1",
            "-cp",
            ".:/opt/java/*",
            "org.junit.platform.console.ConsoleLauncher",
            "execute",
            "--disable-ansi-colors",
            "--disable-banner",
            "--details=summary",
            "--fail-if-no-tests",
            "--reports-dir=.junit",
        ]
        for test in tests:
            launcher += ["--select-class", Path(test).stem]
        return [
            (javac + sorted(str(p) for p in Path("src").rglob("*.java")), None),
            (launcher, None),
        ]
    if language == "javascript":
        config = {
            "rootDir": "/work",
            "transform": {
                r"^.+\.js$": [
                    "/opt/js/node_modules/babel-jest",
                    {"plugins": ["/opt/js/node_modules/@babel/plugin-transform-modules-commonjs"]},
                ]
            },
        }
        return [
            (
                [
                    "/opt/js/node_modules/.bin/jest",
                    "--config",
                    json.dumps(config),
                    "--runInBand",
                    "--no-cache",
                    "--json",
                    "--outputFile=.jest.json",
                    "--runTestsByPath",
                    *tests,
                ],
                None,
            )
        ]
    if language == "rust":
        return [
            (
                ["cargo", "test", "--offline", "--tests", "--", "--include-ignored"],
                rb"test result: ok\. [1-9]\d* passed",
            )
        ]
    raise ValueError("Unsupported test language")


def activate_tests(language, path, body):
    if language == "javascript" and path.endswith(".spec.js"):
        return re.sub(r"\b(?:x(it|test)|(it|test)\.skip)(?=\s*\()", lambda m: m[1] or m[2], body)
    if language == "java" and path.startswith("src/test/"):
        return re.sub(r"(?m)^[ \t]*@Disabled(?:\(.*\))?[ \t]*$", "", body)
    return body


def valid_report(language):
    # Ignore all display output from these runners. Require completed, nonempty suites.
    try:
        if language == "javascript":
            report = json.loads(Path(".jest.json").read_bytes())
            total = report["numTotalTests"]
            return report["success"] is True and total > 0 and report["numPassedTests"] == total
        if language == "cpp":
            summary = ElementTree.parse(".catch.xml").getroot().find("OverallResults")
            if summary is None:
                return False
            return int(summary.attrib["successes"]) > 0 and int(summary.attrib["failures"]) == 0
        if language == "java":
            suite = ElementTree.parse(".junit/TEST-junit-jupiter.xml").getroot()
            return int(suite.attrib["tests"]) > 0 and all(
                int(suite.attrib[k]) == 0 for k in ("errors", "failures", "skipped")
            )
    except (OSError, KeyError, TypeError, ValueError, ElementTree.ParseError):
        return False
    return True


def run(request):
    language = request["language"]
    if language != "python" and not Path("/opt/polyglot-v1").is_file():
        raise RuntimeError("Missing Polyglot toolchain")
    for name, body in request["files"].items():
        path = Path(name)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("Invalid path")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(activate_tests(language, name, body), encoding="utf-8")
        path.chmod(0o444)

    env = dict(
        PATH="/opt/rust/bin:/usr/local/bin:/usr/bin:/bin",
        HOME="/work",
        TMPDIR="/work",
        LANG="C.UTF-8",
        GOPROXY="off",
        GOTOOLCHAIN="local",
        GOMAXPROCS="1",
        GOCACHE="/work/.cache/go",
        CARGO_HOME="/work/.cargo",
        CARGO_NET_OFFLINE="true",
        CARGO_BUILD_JOBS="1",
        CARGO_PROFILE_TEST_DEBUG="0",
        CARGO_PROFILE_DEV_DEBUG="0",
        CI="true",
    )
    if language == "go":
        # Go ignores go.mod at the root of TMPDIR. Keep test binaries on the executable work mount.
        env["TMPDIR"] = tempfile.mkdtemp(prefix=".go-tmp-", dir="/work")
    if language == "rust":
        Path(".cargo").mkdir()
        shutil.copyfile("/opt/cargo/config.toml", ".cargo/config.toml")
    deadline = time.monotonic() + request["seconds"]
    for command, success in commands(language, request["tests"]):
        if not shutil.which(command[0], path=env["PATH"]):
            raise RuntimeError("Missing test executable")
        # A fixed success string or a premature zero exit is insufficient. Python
        # consumes a fresh challenge before importing any submitted module.
        proof = secrets.token_hex(32).encode() if language == "python" else b""
        with tempfile.TemporaryFile(dir="/tmp") as log:
            try:
                result = subprocess.run(
                    command,
                    input=proof,
                    stdout=log,
                    stderr=subprocess.DEVNULL if proof else subprocess.STDOUT,
                    env=env,
                    timeout=max(0, deadline - time.monotonic()),
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return "timed_out"
            log.seek(max(0, log.tell() - 65536))
            tail = log.read()
        if proof and tail != proof:
            return "failed"
        if result.returncode or (success is not None and not re.search(success, tail)):
            if language == "rust" and b"offline mode" in tail:
                raise RuntimeError("Missing offline dependency")
            return "failed"
    if not valid_report(language):
        return "failed"
    for name, body in request["files"].items():
        path = Path(name)
        if (
            path.is_symlink()
            or not path.is_file()
            or path.read_bytes() != activate_tests(language, name, body).encode()
        ):
            return "failed"
    return "passed"


if __name__ == "__main__":
    if not sys.flags.isolated or Path.cwd() != Path("/work") or not Path("/.dockerenv").exists():
        raise RuntimeError("Container-only entry point")
    # Block same-UID children from opening the supervisor's descriptors via procfs.
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        raise RuntimeError("Cannot isolate grading supervisor")
    outcome = run(json.load(sys.stdin))
    sys.exit({"passed": 20, "failed": 21, "timed_out": 22}[outcome])
