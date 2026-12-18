# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for repository-tracked zero-hardcoded CI/CD scripts in scripts/cicd/."""

from __future__ import annotations

import importlib.util
import json
import os
import re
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
    "check_anti_poison.py",
    "check_blacklist.py",
    "check_issue_link.py",
    "check_pr_size.py",
    "check_ruff.py",
    "check_sca.py",
    "check_st.py",
    "check_ut.py",
    "common.py",
    "create_label.py",
    "get_label.py",
    "upload_check_result.py",
}
FORBIDDEN_LITERALS = (
    "openjiuwen-ci",
    "openJiuwen",
    "co-rsi",
    "cn-north-4.myhuaweicloud",
)


def _load_common() -> Any:
    path = CICD_DIR / "common.py"
    spec = importlib.util.spec_from_file_location("cicd_common", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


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
        self.anti_poison_pass: bool = True
        self.sca_unconfirmed: int = 0
        self.apig_headers: list[dict[str, str]] = []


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
            if path == "/action-api/scan/result":
                state.apig_headers.append({k.lower(): v for k, v in self.headers.items()})
                self._send_json(
                    200,
                    {
                        "code": 200,
                        "data": {
                            "state": "success",
                            "unconfirmedFileNum": state.sca_unconfirmed,
                            "prResult": "https://apig.example/sca/sca-1",
                        },
                    },
                )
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
            if path == "/openlibing-anti-poison/action-pr/scan":
                state.apig_headers.append({k.lower(): v for k, v in self.headers.items()})
                self._send_json(200, {"code": 200, "result": {"scanId": "ap-1"}})
                return
            if path == "/openlibing-anti-poison/action-pr/query-status":
                state.apig_headers.append({k.lower(): v for k, v in self.headers.items()})
                self._send_json(
                    200,
                    {
                        "code": 200,
                        "result": {
                            "isPass": state.anti_poison_pass,
                            "url": "https://apig.example/anti-poison/ap-1",
                        },
                    },
                )
                return
            if path == "/action-api/scan/pr":
                state.apig_headers.append({k.lower(): v for k, v in self.headers.items()})
                self._send_json(200, {"code": 200, "data": "sca-1"})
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


def _build_env(bin_dir: Path, base_url: str, blacklist_file: Path) -> dict[str, str]:
    env = dict(os.environ)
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
            "OPENLIBING_APIG_URL": base_url,
            "OPENLIBING_REGION": "cn-north-4",
            "OPENLIBING_AK": "apig-ak-001",
            "OPENLIBING_SK": "apig-sk-secret-001",
            "OPENLIBING_PROJECT_NAME": "demo-proj",
            "ANTI_POISON_POLL_INTERVAL": "0.02",
            "SCA_POLL_INTERVAL": "0.02",
            "BLACKLIST_FILE": str(blacklist_file),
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


def test_apig_v11_signer_produces_expected_auth_header() -> None:
    common = _load_common()
    apig = common.ApigV11Client(ak="demo-ak", sk="demo-sk", region="cn-north-4")
    signed = apig.sign_headers(
        "POST",
        "https://apig.example.invalid/openlibing-anti-poison/action-pr/scan",
        headers={"x-stage": "RELEASE"},
        body='{"projectName":"demo"}',
        sdk_date="20260102T030405Z",
    )
    assert signed["x-sdk-date"] == "20260102T030405Z"
    assert re.fullmatch(
        r"V11-HMAC-SHA256 Credential=demo-ak/20260102/cn-north-4/apic, "
        r"SignedHeaders=content-type;host;x-sdk-date;x-stage, "
        r"Signature=[0-9a-f]{64}",
        signed["Authorization"],
    )


def test_cicd_three_stage_pipeline_all_pass_end_to_end(tmp_path: Path) -> None:
    state = _MockCiState()
    server, base_url = _start_mock_server(state)
    try:
        bin_dir, store_dir = _install_fake_obsutil(tmp_path)
        blacklist_file = tmp_path / "blacklist.txt"
        blacklist_file.write_text("# comment\nFORBIDDEN_SENTINEL_XYZ\n", encoding="utf-8")
        env = _build_env(bin_dir, base_url, blacklist_file)

        assert _run_script("create_label.py", env).returncode == 0
        assert "ci-running" in state.labels
        assert "ci-failed" not in state.labels
        assert "pipeline number:42" in state.comments[0]

        assert _run_script("check_issue_link.py", env).returncode == 0
        assert _run_script("check_pr_size.py", env).returncode == 0
        assert _run_script("check_blacklist.py", env).returncode == 0
        assert _run_script("check_anti_poison.py", env).returncode == 0
        assert _run_script("check_sca.py", env).returncode == 0
        assert _run_script(
            "upload_check_result.py",
            env,
            "--type",
            "codecheck",
            "--status",
            "0",
            "--url",
            "https://codecheck.example/report/42",
        ).returncode == 0

        assert state.apig_headers
        assert all(hdr.get("authorization", "").startswith("V11-HMAC-SHA256 ") for hdr in state.apig_headers)
        assert all(hdr.get("x-stage") == "RELEASE" for hdr in state.apig_headers)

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


def test_cicd_failure_paths_and_blacklist_redaction(tmp_path: Path) -> None:
    state = _MockCiState()
    state.files.append(
        {
            "filename": "src/leak.py",
            "additions": 1,
            "deletions": 0,
            "patch": "@@ -1,0 +1,1 @@\n+# contains FORBIDDEN_SENTINEL_XYZ token\n",
        }
    )
    state.anti_poison_pass = False
    state.sca_unconfirmed = 2

    server, base_url = _start_mock_server(state)
    try:
        bin_dir, store_dir = _install_fake_obsutil(tmp_path)
        blacklist_file = tmp_path / "blacklist.txt"
        blacklist_file.write_text("FORBIDDEN_SENTINEL_XYZ\n", encoding="utf-8")
        env = _build_env(bin_dir, base_url, blacklist_file)

        assert _run_script("check_issue_link.py", env).returncode == 0
        assert _run_script("check_pr_size.py", env).returncode == 0

        bl_res = _run_script("check_blacklist.py", env)
        assert bl_res.returncode == 1
        bl_json = store_dir / "test-bucket" / "demo-repo" / "blacklist" / "42" / "blacklist.json"
        bl_text = bl_json.read_text(encoding="utf-8")
        assert "FORBIDDEN_SENTINEL_XYZ" not in bl_text
        assert "FORBIDDEN_SENTINEL_XYZ" not in bl_res.stdout
        assert "FORBIDDEN_SENTINEL_XYZ" not in bl_res.stderr

        assert _run_script("check_anti_poison.py", env).returncode == 1
        assert _run_script("check_sca.py", env).returncode == 1
        assert _run_script("upload_check_result.py", env, "--type", "codecheck", "--status", "failed").returncode == 0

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
    finally:
        server.shutdown()
        server.server_close()


def _init_minimal_st_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    (repo / "scripts").mkdir(parents=True)
    (repo / "src/corsi").mkdir(parents=True)
    (repo / "tests/system_tests").mkdir(parents=True)
    shutil.copyfile(PROJECT / "pyproject.toml", repo / "pyproject.toml")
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


def test_check_ut_st_and_ruff_wrappers_feed_get_label(tmp_path: Path) -> None:
    state = _MockCiState()
    state.files = [{"filename": "README.md", "additions": 1, "deletions": 0, "patch": "@@ -1 +1 @@\n+# Demo\n"}]
    server, base_url = _start_mock_server(state)
    try:
        bin_dir, store_dir = _install_fake_obsutil(tmp_path)
        blacklist_file = tmp_path / "blacklist.txt"
        blacklist_file.write_text("FORBIDDEN_SENTINEL_XYZ\n", encoding="utf-8")
        env = _build_env(bin_dir, base_url, blacklist_file)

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

        for step, extra in (
            ("check_issue_link.py", ()),
            ("check_pr_size.py", ()),
            ("check_blacklist.py", ()),
            ("check_anti_poison.py", ()),
            ("check_sca.py", ()),
            ("upload_check_result.py", ("--type", "codecheck", "--status", "0")),
        ):
            assert _run_script(step, env, *extra).returncode == 0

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
    (tmp_path / "src").mkdir()
    (tmp_path / "src/mod.py").write_text("VALUE = 1\n", encoding="utf-8")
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
    assert "`os` imported" not in text
    assert "sys.stdout.write" not in text


def test_catches_prod_tid251_and_f821_and_ignores_prod_f401(tmp_path: Path) -> None:
    _seed_ruff_repo(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src/demo.py").write_text(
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
    (tmp_path / "src").mkdir()
    (tmp_path / "src/good.py").write_text("VALUE = 1\n", encoding="utf-8")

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

    (tmp_path / "src/bad.py").write_text("def f():\n    return missing_sym\n", encoding="utf-8")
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
