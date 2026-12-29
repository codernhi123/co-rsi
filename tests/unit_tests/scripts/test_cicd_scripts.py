# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for repository-tracked zero-hardcoded CI/CD scripts in scripts/cicd/."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import pytest

from scripts.cicd import check_ruff
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit

CICD_DIR = PROJECT / "scripts" / "cicd"
EXPECTED_FILES = {
    "README.md",
    "check_issue_link.py",
    "check_pr_size.py",
    "check_ruff.py",
    "check_st.py",
    "check_ut.py",
    "common.py",
    "create_label.py",
    "get_label.py",
}
FORBIDDEN_LITERALS = (
    "openjiuwen-ci",
    "openJiuwen",
    "co-rsi",
    "cn-north-4.myhuaweicloud",
)


class _MockCiState:
    def __init__(self) -> None:
        self.labels: list[str] = ["ci-failed"]
        self.comments: list[str] = []
        self.issues: list[dict[str, Any]] = [{"number": 75, "id": 75}]
        self.pr_body: str = "Refs #75"
        self.files: list[dict[str, Any]] = [
            {
                "filename": "src/demo.py",
                "additions": 10,
                "deletions": 2,
                "patch": "@@ -1,0 +1,2 @@\n+x = 1\n+y = 2\n",
            },
            {
                "filename": "uv.lock",
                "additions": 5000,
                "deletions": 0,
                "patch": "",
            },
        ]


def _start_mock_server(state: _MockCiState) -> tuple[ThreadingHTTPServer, str]:
    class _MockServer(ThreadingHTTPServer):
        daemon_threads = True

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, body: Any) -> None:
            self.close_connection = True
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> Any:
            length = int(self.headers.get("Content-Length") or "0")
            if not length:
                return None
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            path = parsed.path
            if path == "/api/v5/repos/demo-org/demo-repo/pulls/42":
                self._send_json(
                    200,
                    {
                        "number": 42,
                        "body": state.pr_body,
                        "labels": [{"name": name} for name in state.labels],
                    },
                )
                return
            if path == "/api/v5/repos/demo-org/demo-repo/pulls/42/issues":
                page = 2 if "page=2" in parsed.query else 1
                self._send_json(200, state.issues if page == 1 else [])
                return
            if path == "/api/v5/repos/demo-org/demo-repo/pulls/42/files":
                page = 2 if "page=2" in parsed.query else 1
                self._send_json(200, state.files if page == 1 else [])
                return
            self._send_json(404, {"message": f"not found: {path}"})

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            payload = self._read_json()
            if path == "/api/v5/repos/demo-org/demo-repo/pulls/42/labels":
                for name in payload or []:
                    if name not in state.labels:
                        state.labels.append(name)
                self._send_json(201, [{"name": name} for name in state.labels])
                return
            if path == "/api/v5/repos/demo-org/demo-repo/pulls/42/comments":
                state.comments.append(str((payload or {}).get("body") or ""))
                self._send_json(201, {"id": len(state.comments)})
                return
            self._send_json(404, {"message": f"not found: {path}"})

        def do_DELETE(self) -> None:  # noqa: N802
            prefix = "/api/v5/repos/demo-org/demo-repo/pulls/42/labels/"
            path = urlsplit(self.path).path
            if path.startswith(prefix):
                label = unquote(path[len(prefix) :])
                if label in state.labels:
                    state.labels.remove(label)
                    self._send_json(200, {})
                    return
            self._send_json(404, {"message": f"label not found: {path}"})

    server = _MockServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def _install_fake_obsutil(tmp_path: Path) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    store_dir = tmp_path / "obs_store"
    store_dir.mkdir(parents=True, exist_ok=True)
    obsutil = bin_dir / "obsutil"
    obsutil.write_text(
        f"""#!{sys.executable}
import shutil
import sys
from pathlib import Path

STORE = Path({str(store_dir)!r})

def to_store_path(uri: str) -> Path:
    assert uri.startswith("obs://"), f"unexpected uri: {{uri}}"
    return STORE / uri[len("obs://"):].strip("/")

args = sys.argv[1:]
if not args or args[0] == "config":
    sys.exit(0)
if args[0] == "rm":
    target = to_store_path(args[1])
    if target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)
    sys.exit(0)
if args[0] == "cp":
    src, dst = args[1], args[2]
    flags = set(args[3:])
    if dst.startswith("obs://"):
        dst_dir = to_store_path(dst)
        dst_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst_dir / Path(src).name)
        sys.exit(0)
    if src.startswith("obs://"):
        src_path = to_store_path(src)
        if "-r" in flags:
            if not src_path.is_dir():
                sys.exit(1)
            dst_dir = Path(dst)
            dst_dir.mkdir(parents=True, exist_ok=True)
            for item in src_path.iterdir():
                if item.is_file():
                    shutil.copy2(item, dst_dir / item.name)
            sys.exit(0)
        if not src_path.is_file():
            sys.exit(1)
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_path, dst)
        sys.exit(0)
sys.exit(2)
""",
        encoding="utf-8",
    )
    obsutil.chmod(obsutil.stat().st_mode | stat.S_IXUSR)
    return bin_dir, store_dir


_STRIPPED_CI_ENV_VARS = (
    "PR_BASE_SHA",
    "PR_MAX_FILES",
    "PR_MAX_LINES",
    "PR_SIZE_IGNORE_GLOBS",
    "REPO",
    "REQUIRE_BODY_ISSUE_REF",
    "POST_RUNNING_COMMENT",
    "ENABLED_CHECKS",
    "LABEL_RUNNING",
    "LABEL_SUCCESS",
    "LABEL_FAILED",
    "XML_SWITCH",
)


def _build_env(bin_dir: Path, base_url: str) -> dict[str, str]:
    env = dict(os.environ)
    for key in _STRIPPED_CI_ENV_VARS:
        env.pop(key, None)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(
        {
            "PR_ID": "42",
            "REPO_OWNER": "demo-org",
            "REPO_NAME": "demo-repo",
            "GITCODE_API_BASE": f"{base_url}/api/v5",
            "GITCODE_TOKEN": "test-gitcode-token",
            "OBS_BUCKET": "test-bucket",
            "OBS_ENDPOINT": "obs.example.invalid",
            "OBS_AK": "test-obs-ak",
            "OBS_SK": "test-obs-sk",
            "BLACKLIST_DOC_URL": "https://docs.example/blacklist",
        }
    )
    return env


def _run_script(script_name: str, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(CICD_DIR / script_name), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _seed_obs(store_dir: Path, obs_type: str, files: dict[str, str]) -> None:
    root = store_dir / "test-bucket" / "demo-repo" / obs_type / "42"
    root.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (root / name).write_text(content, encoding="utf-8")


def test_cicd_scripts_layout_and_zero_hardcoding() -> None:
    present = {p.name for p in CICD_DIR.iterdir() if p.name != "__pycache__"}
    assert present == EXPECTED_FILES
    assert not any(name.endswith(".sh") for name in present)

    for path in sorted(CICD_DIR.iterdir()):
        if path.name == "__pycache__" or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        folded = text.casefold()
        for literal in FORBIDDEN_LITERALS:
            assert literal.casefold() not in folded, f"{path.name} contains forbidden literal {literal}"


def test_cicd_three_stage_pipeline_all_pass_end_to_end(tmp_path: Path) -> None:
    state = _MockCiState()
    server, base_url = _start_mock_server(state)
    try:
        bin_dir, store_dir = _install_fake_obsutil(tmp_path)
        env = _build_env(bin_dir, base_url)

        assert _run_script("create_label.py", env).returncode == 0
        assert "ci-running" in state.labels
        assert "ci-failed" not in state.labels
        assert "pipeline number:42" in state.comments[0]

        assert _run_script("check_issue_link.py", env).returncode == 0
        assert _run_script("check_pr_size.py", env).returncode == 0

        _seed_obs(
            store_dir,
            "codecheck",
            {"codecheck.json": '{"status":"0","url":"https://codecheck.example/report/42"}\n'},
        )
        _seed_obs(store_dir, "blacklist", {"blacklist.json": '{"status":"0"}\n'})
        _seed_obs(
            store_dir,
            "anti_poison",
            {"anti_poison.json": '{"status":"0","url":"https://apig.example/anti-poison/ap-1"}\n'},
        )
        _seed_obs(
            store_dir,
            "sca",
            {"sca.json": '{"status":"0","url":"https://apig.example/sca/sca-1"}\n'},
        )

        _seed_obs(
            store_dir,
            "ut",
            {
                "ut_result.json": '{"status":"0"}\n',
                "unit_test_report.html": '<span class="passed">10 Passed</span><span class="failed">0 Failed</span>',
            },
        )
        _seed_obs(
            store_dir,
            "replay-st",
            {
                "st_result.json": '{"status":"0"}\n',
                "st_report.html": '<span class="passed">2 Passed</span><span class="error">0 Errors</span>',
            },
        )
        _seed_obs(store_dir, "ruff_codecheck", {})

        res = _run_script("get_label.py", env)
        assert res.returncode == 0, res.stderr
        assert "ci-successful" in state.labels
        assert "ci-running" not in state.labels

        table = state.comments[-1]
        assert table.count("&#9989;SUCCESS") == 9
        assert "&#10060;FAILED" not in table
        assert table.count("<th>N/A</th>") >= 2
    finally:
        server.shutdown()
        server.server_close()


def test_cicd_failure_paths_feed_get_label(tmp_path: Path) -> None:
    state = _MockCiState()
    server, base_url = _start_mock_server(state)
    try:
        bin_dir, store_dir = _install_fake_obsutil(tmp_path)
        env = _build_env(bin_dir, base_url)

        assert _run_script("check_issue_link.py", env).returncode == 0
        assert _run_script("check_pr_size.py", env).returncode == 0

        _seed_obs(store_dir, "codecheck", {"codecheck.json": '{"status":"1"}\n'})
        _seed_obs(store_dir, "blacklist", {"blacklist.json": '{"status":"1"}\n'})
        _seed_obs(store_dir, "anti_poison", {"anti_poison.json": '{"status":"1"}\n'})
        _seed_obs(store_dir, "sca", {"sca.json": '{"status":"1"}\n'})

        _seed_obs(
            store_dir,
            "ut",
            {
                "ut_result.json": '{"status":"0"}\n',
                "unit_test_report.html": '<span class="failed">1 Failed</span>',
            },
        )
        _seed_obs(
            store_dir,
            "replay-st",
            {
                "st_result.json": '{"status":"1"}\n',
                "st_report.html": '<span class="failed">1 Failed</span>',
            },
        )
        _seed_obs(store_dir, "ruff_codecheck", {"ruff_codecheck.md": "# Ruff Codecheck Report\n"})

        res = _run_script("get_label.py", env)
        assert res.returncode == 1
        assert "ci-failed" in state.labels
        assert "ci-running" not in state.labels
        assert "ci-successful" not in state.labels

        table = state.comments[-1]
        assert table.count("&#10060;FAILED") == 7
        assert table.count("&#9989;SUCCESS") == 2
        assert "https://docs.example/blacklist" in table
    finally:
        server.shutdown()
        server.server_close()


def _init_minimal_st_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    (repo / "scripts").mkdir(parents=True)
    (repo / "src/corsi").mkdir(parents=True)
    (repo / "tests/system_tests").mkdir(parents=True)
    shutil.copyfile(PROJECT / "pyproject.toml", repo / "pyproject.toml")
    shutil.copyfile(PROJECT / "scripts/_selection_common.py", repo / "scripts/_selection_common.py")
    shutil.copyfile(PROJECT / "scripts/select_st.py", repo / "scripts/select_st.py")
    (repo / "scripts/st_selection.json").write_text(
        json.dumps(
            {
                "version": 1,
                "exempt_files": ["README.md"],
                "exempt_prefixes": ["docs/"],
                "ci_smoke": ["tests/system_tests/test_smoke.py"],
                "groups": {
                    "demo": {
                        "sources": ["src/corsi/"],
                        "replay_e2e": ["tests/system_tests/test_local.py"],
                        "live_env": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (repo / "src/corsi/mod.py").write_text("VAL = 1\n", encoding="utf-8")
    (repo / "tests/system_tests/test_smoke.py").write_text(
        "import pytest\n\npytestmark = pytest.mark.replay_e2e\n\ndef test_smoke():\n    pass\n",
        encoding="utf-8",
    )
    (repo / "tests/system_tests/test_local.py").write_text(
        "import pytest\n\npytestmark = pytest.mark.replay_e2e\n\ndef test_local():\n    pass\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    git = shutil.which("git")
    assert git is not None, "git executable not found"
    subprocess.run([git, "init", "-q"], cwd=repo, check=True)
    subprocess.run([git, "config", "user.name", "Tester"], cwd=repo, check=True)
    subprocess.run([git, "config", "user.email", "tester@example.com"], cwd=repo, check=True)
    subprocess.run([git, "add", "."], cwd=repo, check=True)
    subprocess.run([git, "commit", "-q", "-m", "base"], cwd=repo, check=True)


def test_check_ut_st_and_ruff_wrappers_feed_get_label(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PR_BASE_SHA", "deadbeef" * 5)
    monkeypatch.setenv("PR_SIZE_IGNORE_GLOBS", "only-one.lock")
    state = _MockCiState()
    state.files = [{"filename": "README.md", "additions": 1, "deletions": 0, "patch": "@@ -1 +1 @@\n+# Demo\n"}]
    server, base_url = _start_mock_server(state)
    try:
        bin_dir, store_dir = _install_fake_obsutil(tmp_path)
        env = _build_env(bin_dir, base_url)
        assert "PR_BASE_SHA" not in env
        assert "PR_SIZE_IGNORE_GLOBS" not in env

        ut_repo = tmp_path / "ut_repo"
        ut_repo.mkdir()
        (ut_repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\ntestpaths = [\".\"]\n", encoding="utf-8")
        (ut_repo / "test_sample.py").write_text(
            "import os\n\n"
            "def test_credentials_stripped() -> None:\n"
            "    for secret_key in ('OBS_AK', 'OBS_SK', 'GITCODE_TOKEN'):\n"
            "        assert secret_key not in os.environ\n",
            encoding="utf-8",
        )
        ut_html = tmp_path / "out/unit_test_report.html"
        ut_xml = tmp_path / "out/ut_result.xml"
        ut_res = _run_script(
            "check_ut.py",
            env,
            "--root",
            str(ut_repo),
            "--html",
            str(ut_html),
            "--junitxml",
            str(ut_xml),
            "--workers",
            "0",
            "--check-xml",
            "--targets",
            "test_sample.py",
        )
        assert ut_res.returncode == 0, ut_res.stderr
        assert json.loads((store_dir / "test-bucket/demo-repo/ut/42/ut_result.json").read_text()) == {"status": "0"}
        assert (store_dir / "test-bucket/demo-repo/ut/42/unit_test_report.html").is_file()

        st_repo = tmp_path / "st_repo"
        _init_minimal_st_repo(st_repo)
        st_html = tmp_path / "out/st_report.html"
        st_xml = tmp_path / "out/st_result.xml"
        st_res = _run_script(
            "check_st.py",
            env,
            "--root",
            str(st_repo),
            "--html",
            str(st_html),
            "--junitxml",
            str(st_xml),
            "--skip-cassettes",
        )
        assert st_res.returncode == 0, st_res.stderr
        assert json.loads((store_dir / "test-bucket/demo-repo/replay-st/42/st_result.json").read_text()) == {
            "status": "0"
        }
        assert (store_dir / "test-bucket/demo-repo/replay-st/42/st_report.html").is_file()

        _seed_obs(store_dir, "ruff_codecheck", {"ruff_codecheck.md": "stale\n"})
        ruff_res = _run_script(
            "check_ruff.py",
            env,
            "--root",
            str(ut_repo),
            "--report",
            str(tmp_path / "out/ruff_codecheck.md"),
        )
        assert ruff_res.returncode == 0, ruff_res.stderr
        assert not (store_dir / "test-bucket/demo-repo/ruff_codecheck/42/ruff_codecheck.md").exists()

        assert _run_script("check_issue_link.py", env).returncode == 0
        assert _run_script("check_pr_size.py", env).returncode == 0

        _seed_obs(store_dir, "codecheck", {"codecheck.json": '{"status":"0"}\n'})
        _seed_obs(store_dir, "blacklist", {"blacklist.json": '{"status":"0"}\n'})
        _seed_obs(store_dir, "anti_poison", {"anti_poison.json": '{"status":"0"}\n'})
        _seed_obs(store_dir, "sca", {"sca.json": '{"status":"0"}\n'})

        final_res = _run_script("get_label.py", env)
        assert final_res.returncode == 0, final_res.stderr
        assert "ci-successful" in state.labels
        assert state.comments[-1].count("&#9989;SUCCESS") == 9
    finally:
        server.shutdown()
        server.server_close()


def _seed_ruff_repo(root: Path) -> None:
    shutil.copyfile(PROJECT / "pyproject.toml", root / "pyproject.toml")


def test_clean_repo_writes_no_report_and_removes_stale_report(tmp_path: Path) -> None:
    _seed_ruff_repo(tmp_path)
    (tmp_path / "corsi").mkdir()
    (tmp_path / "corsi/mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    test_dir = tmp_path / "tests/unit_tests"
    test_dir.mkdir(parents=True)
    (test_dir / "test_ok.py").write_text("def test_ok():\n    assert 1 == 1\n", encoding="utf-8")

    report = tmp_path / "artifacts/ruff_report.md"
    report.parent.mkdir(parents=True)
    report.write_text("stale report\n", encoding="utf-8")

    rc = check_ruff.main(["--root", str(tmp_path), "--report", str(report)])
    assert rc == 0
    assert not report.exists()


def test_catches_test_f821_f823_and_ignores_test_f401_and_stdout(tmp_path: Path) -> None:
    _seed_ruff_repo(tmp_path)
    st_dir = tmp_path / "tests/system_tests"
    st_dir.mkdir(parents=True)
    (st_dir / "test_broken.py").write_text(
        "import os\n"
        "import sys\n\n"
        "later = 0\n\n"
        "def test_broken():\n"
        "    sys.stdout.write('ok\\n')\n"
        "    value = missing_name\n"
        "    _ = later\n"
        "    later = 1\n"
        "    return value\n",
        encoding="utf-8",
    )

    report = tmp_path / "ruff_report.md"
    rc = check_ruff.main(["--root", str(tmp_path), "--report", str(report)])
    assert rc == 1
    assert report.is_file()
    text = report.read_text(encoding="utf-8")
    assert "undefined-name" in text
    assert "missing_name" in text
    assert "undefined-local-with-import" in text or "undefined-local" in text
    assert "`os` imported" in text
    assert "sys.stdout.write" not in text


def test_catches_prod_tid251_and_f821_and_ignores_prod_f401(tmp_path: Path) -> None:
    _seed_ruff_repo(tmp_path)
    (tmp_path / "corsi").mkdir()
    (tmp_path / "corsi/demo.py").write_text(
        "import json\n"
        "import sys\n\n"
        "def run() -> int:\n"
        "    sys.stdout.write('bad\\n')\n"
        "    return missing_symbol\n",
        encoding="utf-8",
    )

    report = tmp_path / "ruff_report.md"
    rc = check_ruff.main(["--root", str(tmp_path), "--report", str(report)])
    assert rc == 1
    assert report.is_file()
    text = report.read_text(encoding="utf-8")
    assert "banned-api" in text
    assert "sys.stdout.write" in text
    assert "missing_symbol" in text
    assert "`json` imported" not in text


def test_local_dir_sync_cleans_stale_and_publishes_failure_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_ruff_repo(tmp_path)
    (tmp_path / "corsi").mkdir()
    (tmp_path / "corsi/good.py").write_text("VALUE = 1\n", encoding="utf-8")

    local_dir = tmp_path / "local_obs"
    stale_mirror = local_dir / "demo-repo/ruff_codecheck/42/ruff_codecheck.md"
    stale_mirror.parent.mkdir(parents=True)
    stale_mirror.write_text("stale failure\n", encoding="utf-8")
    report = tmp_path / "ruff_codecheck.md"

    monkeypatch.setenv("PR_ID", "42")
    monkeypatch.setenv("REPO_OWNER", "demo-org")
    monkeypatch.setenv("REPO_NAME", "demo-repo")

    rc_clean = check_ruff.main(
        ["--root", str(tmp_path), "--report", str(report), "--local-dir", str(local_dir), "--skip-upload"]
    )
    assert rc_clean == 0
    assert not stale_mirror.exists()
    assert not report.exists()

    (tmp_path / "corsi/bad.py").write_text("def f():\n    return missing_sym\n", encoding="utf-8")
    rc_fail = check_ruff.main(
        ["--root", str(tmp_path), "--report", str(report), "--local-dir", str(local_dir), "--skip-upload"]
    )
    assert rc_fail == 1
    assert report.is_file()
    assert stale_mirror.is_file()
    assert "missing_sym" in stale_mirror.read_text(encoding="utf-8")


def test_real_repository_passes_check_ruff(tmp_path: Path) -> None:
    report = tmp_path / "ruff_report.md"
    rc = check_ruff.main(["--report", str(report)])
    assert rc == 0
    assert not report.exists()


def _load_cicd_modules(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    monkeypatch.syspath_prepend(str(CICD_DIR))
    import check_pr_size as pr_size_mod
    import common as common_mod

    return common_mod, pr_size_mod


def test_gitcode_pages_stops_on_unpaginated_and_repeated_payloads(monkeypatch: pytest.MonkeyPatch) -> None:
    common_mod, _ = _load_cicd_modules(monkeypatch)
    repo = common_mod.RepoContext(
        pr_id=42,
        owner="demo-org",
        name="demo-repo",
        api_base="https://api.example/api/v5",
        token="test-token",
    )
    client = common_mod.GitCodeClient(repo)

    # Case 1: server ignores per_page and returns 120 items on page 1.
    calls: list[str] = []
    full_120 = [{"filename": f"docs/f{i}.md"} for i in range(120)]

    def fake_unpaginated(method: str, rel_path: str, payload: Any = None) -> Any:
        del method, payload
        calls.append(rel_path)
        return full_120

    monkeypatch.setattr(client, "request", fake_unpaginated)
    assert len(client.list_pr_files()) == 120
    assert len(calls) == 1

    # Case 2: server ignores pagination and repeats the exact same 100 items on every page.
    calls.clear()
    same_100 = [{"filename": f"src/f{i}.py"} for i in range(100)]

    def fake_repeated(method: str, rel_path: str, payload: Any = None) -> Any:
        del method, payload
        calls.append(rel_path)
        return same_100

    monkeypatch.setattr(client, "request", fake_repeated)
    assert len(client.list_pr_files()) == 100
    assert len(calls) == 2

    # Case 3: normal pagination across two distinct pages (100 + 15).
    calls.clear()
    page1 = [{"filename": f"src/p1_{i}.py"} for i in range(100)]
    page2 = [{"filename": f"src/p2_{i}.py"} for i in range(15)]

    def fake_paginated(method: str, rel_path: str, payload: Any = None) -> Any:
        del method, payload
        calls.append(rel_path)
        return page1 if "page=1&" in rel_path else page2

    monkeypatch.setattr(client, "request", fake_paginated)
    result = client.list_pr_files()
    assert len(result) == 115
    assert len(calls) == 2


def test_pr_size_ignore_patterns_and_unpaginated_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, pr_size_mod = _load_cicd_modules(monkeypatch)
    patterns = [item.strip() for item in pr_size_mod.DEFAULT_IGNORE_GLOBS.split(",") if item.strip()]

    expected_ignored = (
        "docs/README.md",
        "docs/zh/how-to/setup/install.md",
        "./docs/en/explanation/architecture.md",
        ".agents/agent-docs/specs/S-11.md",
        "uv.lock",
    )
    not_ignored = [
        path for path in expected_ignored if not pr_size_mod.PrSizeCheck._is_ignored(path, patterns)  # noqa: SLF001
    ]
    assert not not_ignored, f"expected ignored: {not_ignored}"

    expected_counted = (
        "src/docs/helper.py",
        "docs_extra/a.py",
        ".agents/skills/demo/SKILL.md",
        "scripts/cicd/common.py",
    )
    wrongly_ignored = [
        path for path in expected_counted if pr_size_mod.PrSizeCheck._is_ignored(path, patterns)  # noqa: SLF001
    ]
    assert not wrongly_ignored, f"expected counted: {wrongly_ignored}"

    files_calls = 0
    payload_files = (
        [{"filename": f"docs/zh/page_{i}.md", "additions": 100, "deletions": 20} for i in range(110)]
        + [{"filename": f".agents/agent-docs/notes/n{i}.md", "additions": 5, "deletions": 1} for i in range(5)]
        + [{"filename": f"src/mod_{i}.py", "additions": 10, "deletions": 2} for i in range(5)]
    )

    class _UnpaginatedHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            nonlocal files_calls
            self.close_connection = True
            if urlsplit(self.path).path == "/api/v5/repos/demo-org/demo-repo/pulls/42/files":
                files_calls += 1
                raw = json.dumps(payload_files).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

    class _Server(ThreadingHTTPServer):
        daemon_threads = True

    server = _Server(("127.0.0.1", 0), _UnpaginatedHandler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        bin_dir, store_dir = _install_fake_obsutil(tmp_path)
        env = _build_env(bin_dir, f"http://{host}:{port}")
        res = _run_script("check_pr_size.py", env)
        assert res.returncode == 0, res.stderr
        assert files_calls == 1
        result_path = store_dir / "test-bucket" / "demo-repo" / "pr_size" / "42" / "pr_size.json"
        data = json.loads(result_path.read_text(encoding="utf-8"))
        assert data["status"] == "0"
        assert data["files"] == 5
        assert data["lines"] == 50
        assert data["additions"] == 50
        assert data["deletions"] == 10
        assert "ignored=115" in data["message"]
    finally:
        server.shutdown()
        server.server_close()


def test_pr_size_compares_additions_only_against_max_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    common_mod, pr_size_mod = _load_cicd_modules(monkeypatch)
    monkeypatch.setenv("PR_MAX_LINES", "100")
    repo = common_mod.RepoContext(
        pr_id=42,
        owner="demo-org",
        name="demo-repo",
        api_base="https://api.example.invalid/api/v5",
        token="demo-token",
    )

    monkeypatch.setattr(
        common_mod.GitCodeClient,
        "list_pr_files",
        lambda self: [
            {"filename": "src/a.py", "additions": 80, "deletions": 500},
            {"filename": "docs/guide.md", "additions": 200, "deletions": 50},
        ],
    )
    ok_result = pr_size_mod.PrSizeCheck().execute(repo, argparse.Namespace(), None)
    assert ok_result.passed is True
    assert ok_result.payload["lines"] == 80
    assert ok_result.payload["additions"] == 80
    assert ok_result.payload["deletions"] == 500
    assert "additions=80/100" in ok_result.summary

    monkeypatch.setattr(
        common_mod.GitCodeClient,
        "list_pr_files",
        lambda self: [{"filename": "src/a.py", "additions": 101, "deletions": 0}],
    )
    fail_result = pr_size_mod.PrSizeCheck().execute(repo, argparse.Namespace(), None)
    assert fail_result.passed is False
    assert fail_result.payload["lines"] == 101
