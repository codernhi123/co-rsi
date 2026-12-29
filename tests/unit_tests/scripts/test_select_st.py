# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for scripts/select_st.py and scripts/st_selection.json."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from scripts import select_st as st
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


def _init_temp_git_repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    git = st.git_executable()
    subprocess.run([git, "init", "-q"], cwd=repo, check=True)
    subprocess.run([git, "symbolic-ref", "HEAD", "refs/heads/main"], cwd=repo, check=True)
    subprocess.run([git, "config", "user.name", "Tester"], cwd=repo, check=True)
    subprocess.run([git, "config", "user.email", "tester@example.com"], cwd=repo, check=True)
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run([git, "add", "."], cwd=repo, check=True)
    subprocess.run([git, "commit", "-q", "-m", "base"], cwd=repo, check=True)
    base_sha = st.git_resolve(repo, "HEAD")
    return repo, git, base_sha


def test_repo_st_selection_rules_valid_and_tiers_match() -> None:
    paths = st.repo_inventory(PROJECT)
    rules = st.load_st_rules(PROJECT, repo_paths=paths)
    assert rules["version"] == 1
    assert len(rules["groups"]) >= 30
    for name, group in rules["groups"].items():
        for target in group["replay_e2e"]:
            tiers = st._inspect_st_file_tiers(PROJECT, target, rules)  # noqa: SLF001
            assert "replay_e2e" in tiers, f"{name}: {target} missing replay_e2e marker"
        for target in group["live_env"]:
            tiers = st._inspect_st_file_tiers(PROJECT, target, rules)  # noqa: SLF001
            assert "live_env" in tiers, f"{name}: {target} missing live_env marker"


def test_longest_prefix_specificity_and_exemptions() -> None:
    rules = st.load_st_rules(PROJECT)

    meta_plan = st.build_st_plan(
        PROJECT,
        [st.ChangedEntry("M", "corsi/application/meta_agent/loop.py")],
        rules,
        ci_smoke_files=set(),
    )
    assert list(meta_plan.matched_groups) == ["run-meta-agent"]
    assert meta_plan.replay_e2e_local == ["tests/system_tests/run/test_meta_agent_end_to_end.py"]

    lite_plan = st.build_st_plan(
        PROJECT,
        [st.ChangedEntry("M", "corsi/harness/liteagent/runner.py")],
        rules,
        ci_smoke_files=set(),
    )
    assert list(lite_plan.matched_groups) == ["agents-liteagent"]

    run_plan = st.build_st_plan(
        PROJECT,
        [st.ChangedEntry("M", "corsi/application/experiment.py")],
        rules,
        ci_smoke_files=set(),
    )
    assert list(run_plan.matched_groups) == ["run-and-cli"]

    doctor_plan = st.build_st_plan(
        PROJECT,
        [st.ChangedEntry("M", "corsi/application/doctor.py")],
        rules,
    )
    assert doctor_plan.ci_covered == ["tests/system_tests/cli/test_doctor.py"]
    assert doctor_plan.replay_e2e_local == []

    exempt_plan = st.build_st_plan(
        PROJECT,
        [
            st.ChangedEntry("M", "docs/testing.md"),
            st.ChangedEntry("M", ".agents/skills/corsi-review/SKILL.md"),
            st.ChangedEntry("M", "tests/unit_tests/test_agent_lint.py"),
            st.ChangedEntry("M", "README.md"),
        ],
        rules,
    )
    assert exempt_plan.relevant_paths == []
    assert exempt_plan.replay_e2e_local == []
    assert exempt_plan.live_env == []


def test_commit_freshness_rejects_stale_or_working_tree_commit() -> None:
    rules = {
        "version": 1,
        "exempt_prefixes": ["docs/"],
        "exempt_files": [],
        "groups": {
            "sample": {
                "sources": ["src/pkg/"],
                "replay_e2e": ["tests/system_tests/pkg/test_replay.py"],
                "live_env": [],
            }
        },
    }
    plan = st.build_st_plan(PROJECT, [st.ChangedEntry("M", "src/pkg/a.py")], rules, ci_smoke_files=set())
    head_sha = "a1b2c3d4e5f6" + "0" * 28
    report_data = {
        "head_sha": head_sha,
        "replay_e2e": [
            {
                "target": "tests/system_tests/pkg/test_replay.py",
                "status": "passed",
                "passed": 2,
                "failed": 0,
                "errors": 0,
                "skipped": 0,
                "note": "-",
            }
        ],
        "live_env": [],
        "ci_covered": [],
    }
    md_short = st.render_report_markdown(report_data)
    assert f"ST Commit: `{head_sha[:12]}`" in md_short
    assert st.verify_report(plan, md_short, expected_head_sha=head_sha).ok is True

    md_full = md_short.replace(head_sha[:12], head_sha)
    assert st.verify_report(plan, md_full, expected_head_sha=head_sha).ok is True

    other_sha = "f" * 40
    stale = st.verify_report(plan, md_short, expected_head_sha=other_sha)
    assert stale.ok is False
    assert any("Stale ST report" in err for err in stale.errors)

    wt_report = st.verify_report(
        plan,
        st.render_report_markdown({**report_data, "head_sha": "working-tree"}),
        expected_head_sha=head_sha,
    )
    assert wt_report.ok is False
    assert any("working-tree" in err for err in wt_report.errors)

    missing_commit = st.verify_report(
        plan,
        "\n".join(md_short.splitlines()[2:]),
        expected_head_sha=head_sha,
    )
    assert missing_commit.ok is False
    assert any("missing ST Commit" in err for err in missing_commit.errors)


def test_report_rendering_parsing_and_verification_rules() -> None:
    rules = {
        "version": 1,
        "exempt_prefixes": ["docs/"],
        "exempt_files": [],
        "groups": {
            "sample": {
                "sources": ["src/pkg/"],
                "replay_e2e": ["tests/system_tests/pkg/test_replay.py"],
                "live_env": ["tests/system_tests/pkg/test_live.py"],
            }
        },
    }
    plan = st.build_st_plan(PROJECT, [st.ChangedEntry("M", "src/pkg/a.py")], rules, ci_smoke_files=set())
    head_sha = "a" * 40
    report_data = {
        "head_sha": head_sha,
        "replay_e2e": [
            {
                "target": "tests/system_tests/pkg/test_replay.py",
                "status": "passed",
                "passed": 2,
                "failed": 0,
                "errors": 0,
                "skipped": 0,
                "note": "-",
            }
        ],
        "live_env": [
            {
                "target": "tests/system_tests/pkg/test_live.py",
                "status": "skipped",
                "passed": 0,
                "failed": 0,
                "errors": 0,
                "skipped": 0,
                "note": "no docker daemon on laptop",
            }
        ],
        "ci_covered": [],
    }
    md = st.render_report_markdown(report_data)
    assert "<details>" not in md
    assert "corsi-st-receipt" not in md
    assert "耗时" not in md
    assert "<!--" not in md
    assert "| `replay_e2e` | `tests/system_tests/pkg/test_replay.py` | `2 passed` | - |" in md
    assert "| `live_env` | `tests/system_tests/pkg/test_live.py` | `skipped` | no docker daemon on laptop |" in md

    body = "PR description\n\n" + md
    ok_report = st.verify_report(plan, body, expected_head_sha=head_sha, strict_live=False)
    assert ok_report.ok is True
    assert ok_report.skipped_live_env == ["tests/system_tests/pkg/test_live.py"]
    assert ok_report.warnings

    strict_report = st.verify_report(plan, body, expected_head_sha=head_sha, strict_live=True)
    assert strict_report.ok is False
    assert any("--strict-live" in err for err in strict_report.errors)

    # Empty or '-' skip reason on live_env must fail even without --strict-live.
    no_reason = json.loads(json.dumps(report_data))
    no_reason["live_env"][0]["note"] = "-"
    assert st.verify_report(plan, st.render_report_markdown(no_reason), expected_head_sha=head_sha).ok is False

    # Partial skipped replay_e2e must fail.
    partial_skipped = json.loads(json.dumps(report_data))
    partial_skipped["replay_e2e"][0]["skipped"] = 1
    assert st.verify_report(plan, st.render_report_markdown(partial_skipped), expected_head_sha=head_sha).ok is False

    # Whole skipped replay_e2e must fail.
    all_skipped = json.loads(json.dumps(report_data))
    all_skipped["replay_e2e"][0]["status"] = "skipped"
    assert st.verify_report(plan, st.render_report_markdown(all_skipped), expected_head_sha=head_sha).ok is False

    # Missing replay_e2e row must fail.
    missing_row = body.replace("| `replay_e2e` | `tests/system_tests/pkg/test_replay.py` | `2 passed` | - |", "")
    assert st.verify_report(plan, missing_row, expected_head_sha=head_sha).ok is False


def test_run_local_executes_pytest_and_compatible_with_gitcode_comments(tmp_path: Path) -> None:
    st_file = "tests/system_tests/sample/test_sample_replay.py"
    repo, git, base_sha = _init_temp_git_repo(
        tmp_path,
        {
            ".gitignore": "/.cache/\n",
            "pyproject.toml": '[tool.pytest.ini_options]\nmarkers = ["replay_e2e", "live_env"]\n',
            "scripts/ut_selection.json": '{"base": [], "replay_e2e": [], "groups": {}}\n',
            "scripts/st_selection.json": json.dumps(
                {
                    "version": 1,
                    "exempt_prefixes": ["docs/"],
                    "exempt_files": [],
                    "groups": {
                        "pkg": {
                            "sources": ["src/pkg/"],
                            "replay_e2e": [st_file],
                            "live_env": [],
                        }
                    },
                }
            ),
            "src/pkg/mod.py": "X = 1\n",
            st_file: (
                "import pytest\n"
                "pytestmark = pytest.mark.replay_e2e\n"
                "def test_ok():\n"
                "    assert 1 + 1 == 2\n"
            ),
        },
    )
    (repo / "src/pkg/mod.py").write_text("X = 2\n", encoding="utf-8")
    subprocess.run([git, "commit", "-q", "-am", "edit mod"], cwd=repo, check=True)
    head_sha = st.git_resolve(repo, "HEAD")

    rules = st.load_st_rules(repo)
    changes, label = st.collect_local_changes(repo, base=base_sha, head=head_sha)
    plan = st.build_st_plan(repo, changes, rules)
    report_data, passed = st.execute_local_st(repo, plan, head_sha=label)
    assert passed is True
    assert report_data["replay_e2e"][0]["passed"] == 1
    assert report_data["replay_e2e"][0]["failed"] == 0
    md = st.render_report_markdown(report_data)
    assert md.startswith("ST Commit: ") and "<details>" not in md and "<!--" not in md
    assert "1 passed" in md
    assert st.verify_report(plan, md, expected_head_sha=label).ok is True

    # Ensure appending the ST report to the zh-CN PR template preserves all gitcode template comments.
    gitcode_path = PROJECT / ".agents/skills/corsi-contribute/scripts/gitcode.py"
    spec = importlib.util.spec_from_file_location("corsi_gitcode_mod", gitcode_path)
    assert spec is not None and spec.loader is not None
    gitcode_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gitcode_mod)
    template_text = (PROJECT / ".gitcode/PULL_REQUEST_TEMPLATE.zh-CN.md").read_text(encoding="utf-8")
    gitcode_mod.check_pr_comments(template_text + "\n\n" + md, "zh-CN")


def test_check_pr_remote_against_mock_gitcode_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen_auth: list[str] = []
    head_sha = "9" * 40
    changed_file = "corsi/kernel/runtime.py"

    rules = st.load_st_rules(PROJECT)
    plan = st.build_st_plan(PROJECT, [st.ChangedEntry("M", changed_file)], rules)
    valid_report = {
        "head_sha": head_sha,
        "replay_e2e": [
            {
                "target": target,
                "status": "passed",
                "passed": 2,
                "failed": 0,
                "errors": 0,
                "skipped": 0,
                "note": "-",
            }
            for target in plan.replay_e2e_local
        ],
        "live_env": [],
        "ci_covered": plan.ci_covered,
    }
    pr_body_holder = {"body": st.render_report_markdown(valid_report)}

    class _MockServer(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request: object, client_address: object) -> None:
            exc = sys.exc_info()[1]
            if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                return
            super().handle_error(request, client_address)

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_: object) -> None:
            pass

        def do_GET(self) -> None:  # noqa: N802
            self.close_connection = True
            seen_auth.append(self.headers.get("Authorization", ""))
            if self.path == "/api/v5/repos/openJiuwen/co-rsi/pulls/42":
                payload = {"number": 42, "body": pr_body_holder["body"], "head": {"sha": head_sha}}
            elif self.path.startswith("/api/v5/repos/openJiuwen/co-rsi/pulls/42/files"):
                payload = [{"filename": changed_file, "status": "modified"}]
            else:
                self.send_response(404)
                self.end_headers()
                return
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    srv = _MockServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        api_base = f"http://127.0.0.1:{srv.server_port}/api/v5"
        monkeypatch.setenv("GITCODE_TOKEN", "secret-pat-value")
        rc_ok = st.main(
            [
                "--check-pr",
                "--repo",
                "openJiuwen/co-rsi",
                "--pr",
                "42",
                "--api-base",
                api_base,
            ]
        )
        assert rc_ok == 0
        assert seen_auth == ["Bearer secret-pat-value", "Bearer secret-pat-value"]

        pr_body_holder["body"] = "No ST report here"
        rc_fail = st.main(
            [
                "--check-pr",
                "--repo",
                "openJiuwen/co-rsi",
                "--pr",
                "42",
                "--api-base",
                api_base,
            ]
        )
        assert rc_fail == 1

        stale_report = {**valid_report, "head_sha": "8" * 40}
        pr_body_holder["body"] = st.render_report_markdown(stale_report)
        rc_stale = st.main(
            [
                "--check-pr",
                "--repo",
                "openJiuwen/co-rsi",
                "--pr",
                "42",
                "--api-base",
                api_base,
            ]
        )
        assert rc_stale == 1
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)

def test_check_pr_remote_prefers_pr_head_sha_over_local_merge_commit(tmp_path: Path) -> None:
    st_file = "tests/system_tests/pkg/test_replay.py"
    repo, git, base_sha = _init_temp_git_repo(
        tmp_path,
        {
            "pyproject.toml": '[tool.pytest.ini_options]\nmarkers = ["replay_e2e", "live_env"]\n',
            "scripts/st_selection.json": json.dumps(
                {
                    "version": 1,
                    "exempt_prefixes": ["docs/"],
                    "exempt_files": [],
                    "groups": {
                        "pkg": {
                            "sources": ["corsi/pkg/"],
                            "replay_e2e": [st_file],
                            "live_env": [],
                        }
                    },
                }
            ),
            "corsi/pkg/mod.py": "VAL = 1\n",
            st_file: "import pytest\npytestmark = pytest.mark.replay_e2e\ndef test_ok(): pass\n",
        },
    )
    (repo / "corsi/pkg/mod.py").write_text("VAL = 2\n", encoding="utf-8")
    subprocess.run([git, "commit", "-q", "-am", "ci temp merge commit"], cwd=repo, check=True)
    local_merge_sha = st.git_resolve(repo, "HEAD")
    pr_head_sha = "a" * 40
    assert local_merge_sha != pr_head_sha

    rules = st.load_st_rules(repo)
    base_report = {
        "replay_e2e": [
            {
                "target": st_file,
                "status": "passed",
                "passed": 1,
                "failed": 0,
                "errors": 0,
                "skipped": 0,
                "note": "-",
            }
        ],
        "live_env": [],
        "ci_covered": [],
    }
    pr_body_holder = {"body": st.render_report_markdown({**base_report, "head_sha": pr_head_sha})}

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_: object) -> None:
            pass

        def do_GET(self) -> None:  # noqa: N802
            self.close_connection = True
            if self.path != "/api/v5/repos/openJiuwen/co-rsi/pulls/42":
                self.send_response(404)
                self.end_headers()
                return
            encoded = json.dumps(
                {"number": 42, "body": pr_body_holder["body"], "head": {"sha": pr_head_sha}}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        api_base = f"http://127.0.0.1:{srv.server_port}/api/v5"
        report_ok = st.check_pr_remote(
            repo,
            rules,
            repo="openJiuwen/co-rsi",
            pr_number=42,
            token="secret-pat-value",
            api_base=api_base,
            base=base_sha,
        )
        assert report_ok.ok is True
        assert report_ok.recorded_commit == pr_head_sha[:12]

        pr_body_holder["body"] = st.render_report_markdown({**base_report, "head_sha": local_merge_sha})
        report_stale = st.check_pr_remote(
            repo,
            rules,
            repo="openJiuwen/co-rsi",
            pr_number=42,
            token="secret-pat-value",
            api_base=api_base,
            base=base_sha,
        )
        assert report_stale.ok is False
        assert any("stale" in err.lower() for err in report_stale.errors)
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def test_resolve_gitcode_token_errors_when_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITCODE_TOKEN", raising=False)
    with pytest.raises(ValueError, match="Missing GITCODE_TOKEN"):
        st.resolve_gitcode_token(tmp_path)


def test_collect_local_changes_uses_merge_base(tmp_path: Path) -> None:
    repo, git, base_sha = _init_temp_git_repo(
        tmp_path,
        {
            "corsi/kernel/mod.py": "VAL = 1\n",
            "corsi/application/other.py": "OTHER = 1\n",
        },
    )
    subprocess.run([git, "checkout", "-q", "-b", "feat"], cwd=repo, check=True)
    (repo / "corsi/kernel/mod.py").write_text("VAL = 2\n", encoding="utf-8")
    subprocess.run([git, "commit", "-q", "-am", "feat change"], cwd=repo, check=True)
    feat_sha = st.git_resolve(repo, "HEAD")

    # Advance main with an unrelated file after feat branched off.
    subprocess.run([git, "checkout", "-q", base_sha], cwd=repo, check=True)
    subprocess.run([git, "checkout", "-q", "-b", "develop-ahead"], cwd=repo, check=True)
    (repo / "corsi/application/other.py").write_text("OTHER = 2\n", encoding="utf-8")
    subprocess.run([git, "commit", "-q", "-am", "upstream advance"], cwd=repo, check=True)
    develop_sha = st.git_resolve(repo, "HEAD")

    changes, label = st.collect_local_changes(repo, base=develop_sha, head=feat_sha)
    assert [entry.path for entry in changes] == ["corsi/kernel/mod.py"]
    assert label == feat_sha


def test_main_plan_json_writes_to_stdout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    st_file = "tests/system_tests/pkg/test_pkg.py"
    repo, git, base_sha = _init_temp_git_repo(
        tmp_path,
        {
            "scripts/st_selection.json": json.dumps(
                {
                    "version": 1,
                    "exempt_prefixes": ["scripts/"],
                    "exempt_files": [],
                    "groups": {
                        "pkg": {
                            "sources": ["src/pkg/"],
                            "replay_e2e": [st_file],
                            "live_env": [],
                        }
                    },
                }
            ),
            "src/pkg/mod.py": "X = 1\n",
            st_file: "import pytest\npytestmark = pytest.mark.replay_e2e\ndef test_ok():\n    assert True\n",
        },
    )
    (repo / "src/pkg/mod.py").write_text("X = 2\n", encoding="utf-8")
    subprocess.run([git, "commit", "-q", "-am", "edit mod"], cwd=repo, check=True)
    head_sha = st.git_resolve(repo, "HEAD")

    monkeypatch.setattr(st, "ROOT", repo)
    rc = st.main(["--plan", "--json", "--base", base_sha, "--head", head_sha])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["relevant_paths"] == ["src/pkg/mod.py"]
    assert payload["replay_e2e_local"] == [st_file]


def test_ci_smoke_validation_and_plan_coverage(tmp_path: Path) -> None:
    smoke_file = "tests/system_tests/cli/test_doctor.py"
    smoke_node_file = "tests/system_tests/cli/test_cli.py"
    smoke_node = smoke_node_file + "::test_prepare_resumes"
    base_rules = {
        "version": 1,
        "ci_smoke": [smoke_file, smoke_node],
        "exempt_prefixes": ["docs/"],
        "exempt_files": [],
        "groups": {
            "cli": {
                "sources": ["src/corsi/doctor.py", "src/corsi/cli.py"],
                "replay_e2e": [smoke_file, smoke_node_file],
                "live_env": [],
            }
        },
    }
    repo_paths = {smoke_file, smoke_node_file, "src/corsi/doctor.py", "src/corsi/cli.py"}
    parsed = st.parse_st_rules(json.dumps(base_rules), repo_paths=repo_paths)
    assert parsed["ci_smoke"] == [smoke_file, smoke_node]

    plan = st.build_st_plan(
        tmp_path,
        [st.ChangedEntry("M", "src/corsi/doctor.py"), st.ChangedEntry("M", "src/corsi/cli.py")],
        parsed,
    )
    assert plan.ci_covered == [smoke_file]
    assert plan.replay_e2e_local == [smoke_node_file]


@pytest.mark.parametrize(
    "bad_entry",
    [
        "tests/unit_tests/test_x.py",
        "tests/system_tests/cli/",
        "tests/system_tests/cli/test_cli.py::",
        "tests/system_tests/cli/test_missing.py",
    ],
)
def test_ci_smoke_validation_rejects_bad_entries(bad_entry: str) -> None:
    smoke_file = "tests/system_tests/cli/test_doctor.py"
    smoke_node_file = "tests/system_tests/cli/test_cli.py"
    repo_paths = {smoke_file, smoke_node_file, "src/corsi/doctor.py", "src/corsi/cli.py"}
    base_rules = {
        "version": 1,
        "ci_smoke": [bad_entry],
        "exempt_prefixes": ["docs/"],
        "exempt_files": [],
        "groups": {
            "cli": {
                "sources": ["src/corsi/doctor.py", "src/corsi/cli.py"],
                "replay_e2e": [smoke_file, smoke_node_file],
                "live_env": [],
            }
        },
    }
    with pytest.raises(st.RuleError, match="ci_smoke:"):
        st.parse_st_rules(json.dumps(base_rules), repo_paths=repo_paths)


def test_render_gate_html_matches_ci_label_regexes() -> None:
    failed_re = re.compile(r"""<span\s+class=["']failed["']>\s*(\d+)\s*(?:Failed|Failure)[,：;]?\s*</span>""")
    loose_re = re.compile(r"(\d+)\s*(?:Failed|Failure|Error|Errors)")

    skip_html = st.render_gate_html("ST Skipped", passed=0, failed=0, errors=0, skipped=0, details=["exempt"])
    assert [int(m.group(1)) for m in failed_re.finditer(skip_html)] == [0]
    assert [int(m.group(1)) for m in loose_re.finditer(skip_html)] == [0, 0]

    fail_html = st.render_gate_html("ST Failed", failed=2, errors=1, details=["<bad & detail>"])
    assert [int(m.group(1)) for m in failed_re.finditer(fail_html)] == [2]
    assert [int(m.group(1)) for m in loose_re.finditer(fail_html)] == [2, 1]
    assert "&lt;bad &amp; detail&gt;" in fail_html


def test_ci_run_executes_pr_gate_skip_and_smoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    smoke_file = "tests/system_tests/pkg/test_smoke.py"
    local_st = "tests/system_tests/pkg/test_local.py"
    repo, _, _ = _init_temp_git_repo(
        tmp_path,
        {
            "scripts/st_selection.json": json.dumps(
                {
                    "version": 1,
                    "ci_smoke": [smoke_file],
                    "exempt_prefixes": ["docs/"],
                    "exempt_files": [],
                    "groups": {
                        "pkg": {
                            "sources": ["src/pkg/"],
                            "replay_e2e": [local_st],
                            "live_env": [],
                        }
                    },
                }
            ),
            "src/pkg/mod.py": "VAL = 1\n",
            smoke_file: "import pytest\npytestmark = pytest.mark.replay_e2e\ndef test_smoke(): pass\n",
            local_st: "import pytest\npytestmark = pytest.mark.replay_e2e\ndef test_local(): pass\n",
        },
    )

    head_sha = "7" * 40
    pr_state = {"body": "", "files": [{"filename": "src/pkg/mod.py", "status": "modified"}]}

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_: object) -> None:
            pass

        def do_GET(self) -> None:  # noqa: N802
            self.close_connection = True
            if self.path == "/api/v5/repos/openJiuwen/co-rsi/pulls/77":
                payload = {"number": 77, "body": pr_state["body"], "head": {"sha": head_sha}}
            elif self.path.startswith("/api/v5/repos/openJiuwen/co-rsi/pulls/77/files"):
                payload = pr_state["files"]
            else:
                self.send_response(404)
                self.end_headers()
                return
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()

    pytest_calls: list[tuple[list[str], dict[str, str]]] = []
    real_run = subprocess.run

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if len(cmd) >= 3 and cmd[1:3] == ["-m", "pytest"]:
            pytest_calls.append((cmd, dict(kwargs.get("env") or {})))
            for arg in cmd:
                if arg.startswith("--html="):
                    Path(arg.split("=", 1)[1]).write_text(
                        st.render_gate_html("pytest-html", passed=1),
                        encoding="utf-8",
                    )
                elif arg.startswith("--junitxml="):
                    st._write_minimal_junitxml(Path(arg.split("=", 1)[1]), name="ci_smoke")  # noqa: SLF001
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_run(cmd, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(st, "ROOT", repo)
    monkeypatch.setattr(st, "check_st_collection", lambda *_: None)
    monkeypatch.setattr(st.subprocess, "run", fake_run)
    monkeypatch.setenv("GITCODE_TOKEN", "pat-token")

    html_out = tmp_path / "out/st_report.html"
    xml_out = tmp_path / "out/st_result.xml"
    api_base = f"http://127.0.0.1:{srv.server_port}/api/v5"
    loose_re = re.compile(r"(\d+)\s*(?:Failed|Failure|Error|Errors)")

    try:
        # 1. Non-exempt PR missing ST report -> exit 1, fail HTML written, smoke pytest not invoked.
        rc_missing = st.main(
            ["--ci-run", "--repo", "openJiuwen/co-rsi", "--pr", "77", "--api-base", api_base,
             "--html", str(html_out), "--junitxml", str(xml_out), "--skip-cassettes"]
        )
        assert rc_missing == 1
        assert pytest_calls == []
        assert [int(m.group(1)) for m in loose_re.finditer(html_out.read_text(encoding="utf-8"))] == [2, 0]

        # 2. Exempt docs-only PR -> exit 0, 0-failed HTML written, smoke pytest skipped.
        pr_state["files"] = [{"filename": "docs/guide.md", "status": "modified"}]
        rc_exempt = st.main(
            ["--ci-run", "--repo", "openJiuwen/co-rsi", "--pr", "77", "--api-base", api_base,
             "--html", str(html_out), "--junitxml", str(xml_out), "--skip-cassettes"]
        )
        assert rc_exempt == 0
        assert pytest_calls == []
        assert [int(m.group(1)) for m in loose_re.finditer(html_out.read_text(encoding="utf-8"))] == [0, 0]

        # 3. Non-exempt PR with valid ST report -> exit 0, smoke pytest runs with strict replay env.
        pr_state["files"] = [{"filename": "src/pkg/mod.py", "status": "modified"}]
        pr_state["body"] = st.render_report_markdown(
            {
                "head_sha": head_sha,
                "replay_e2e": [
                    {
                        "target": local_st,
                        "status": "passed",
                        "passed": 1,
                        "failed": 0,
                        "errors": 0,
                        "skipped": 0,
                        "note": "-",
                    }
                ],
                "live_env": [],
            }
        )
        rc_ok = st.main(
            ["--ci-run", "--repo", "openJiuwen/co-rsi", "--pr", "77", "--api-base", api_base,
             "--html", str(html_out), "--junitxml", str(xml_out), "--skip-cassettes", "--", "--timeout=120"]
        )
        assert rc_ok == 0
        assert len(pytest_calls) == 1
        cmd, env = pytest_calls[0]
        assert smoke_file in cmd
        assert "--timeout=120" in cmd
        assert env["CI"] == "true"
        assert env["CORSI_REPLAY_MODE"] == "replay"

        # 4. Broken st_selection.json -> exit 7 and error HTML written.
        (repo / "scripts/st_selection.json").write_text("{", encoding="utf-8")
        rc_rule = st.main(
            ["--ci-run", "--repo", "openJiuwen/co-rsi", "--pr", "77", "--api-base", api_base,
             "--html", str(html_out), "--junitxml", str(xml_out), "--skip-cassettes"]
        )
        assert rc_rule == st.RULE_FAILURE
        assert [int(m.group(1)) for m in loose_re.finditer(html_out.read_text(encoding="utf-8"))] == [0, 1]
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def test_exempt_patterns_validation_and_readme_exemptions() -> None:
    base_rules = {
        "version": 1,
        "exempt_prefixes": ["docs/"],
        "exempt_files": ["AGENTS.md"],
        "exempt_patterns": ["**/README.md", "**/README.*.md"],
        "groups": {
            "g": {
                "sources": ["corsi/"],
                "replay_e2e": ["tests/system_tests/cli/test_cli.py"],
                "live_env": [],
            }
        },
    }
    parsed = st.parse_st_rules(json.dumps(base_rules))
    assert parsed["exempt_patterns"] == ["**/README.md", "**/README.*.md"]

    repo_rules = st.load_st_rules(PROJECT)
    readme_entries = [
        st.ChangedEntry("M", "README.md"),
        st.ChangedEntry("M", "README.zh.md"),
        st.ChangedEntry("M", "corsi/algorithm/darwinx/README.md"),
        st.ChangedEntry("M", "corsi/algorithm/darwinx/README.zh.md"),
    ]
    readme_plan = st.build_st_plan(PROJECT, readme_entries, repo_rules)
    assert readme_plan.exempt == sorted(entry.path for entry in readme_entries)
    assert readme_plan.replay_e2e == []
    assert readme_plan.live_env == []

    runtime_md_entries = [
        st.ChangedEntry("M", "examples/swebench/team/prompts/system.md"),
        st.ChangedEntry("M", "examples/swebench/team/skills/team_repair/SKILL.md"),
    ]
    runtime_plan = st.build_st_plan(PROJECT, runtime_md_entries, repo_rules)
    assert runtime_plan.exempt == []
    assert "run-and-cli" in runtime_plan.matched_groups


@pytest.mark.parametrize(
    "bad",
    ["not-a-list", ["../README.md"], ["/README.md"], ["docs/"], ["**/README.md", "**/README.md"]],
)
def test_exempt_patterns_validation_rejects_bad_values(bad: object) -> None:
    invalid = {
        "version": 1,
        "exempt_prefixes": ["docs/"],
        "exempt_files": ["AGENTS.md"],
        "exempt_patterns": bad,
        "groups": {
            "g": {
                "sources": ["corsi/"],
                "replay_e2e": ["tests/system_tests/cli/test_cli.py"],
                "live_env": [],
            }
        },
    }
    with pytest.raises(st.RuleError, match="exempt_patterns"):
        st.parse_st_rules(json.dumps(invalid))


def test_execute_local_st_runs_replay_concurrently_preserves_order_and_serializes_live(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = st.StPlan(
        relevant_paths=["corsi/a.py"],
        replay_e2e=["tests/st_a.py", "tests/st_b.py"],
        replay_e2e_local=["tests/st_a.py", "tests/st_b.py"],
        ci_covered=[],
        live_env=["tests/live_a.py", "tests/live_b.py"],
    )
    calls: list[tuple[str, list[str], int]] = []

    def fake_batch(
        root: Path,
        targets: list[str] | tuple[str, ...],
        marker: str,
        jobs: int,
    ) -> dict[str, dict[str, object]]:
        assert root == tmp_path
        target_list = list(targets)
        calls.append((marker, target_list, jobs))
        return {
            target: {
                "target": target,
                "status": "passed",
                "passed": idx + 1,
                "failed": 0,
                "errors": 0,
                "skipped": 0,
                "note": "-",
            }
            for idx, target in enumerate(target_list)
        }

    monkeypatch.setattr(st, "_run_pytest_batch", fake_batch)
    payload, ok = st.execute_local_st(tmp_path, plan, head_sha="a" * 40, include_live=True, jobs=2)
    assert ok is True
    assert [item["target"] for item in payload["replay_e2e"]] == ["tests/st_a.py", "tests/st_b.py"]
    assert [item["target"] for item in payload["live_env"]] == ["tests/live_a.py", "tests/live_b.py"]
    assert calls == [
        ("replay_e2e", ["tests/st_a.py", "tests/st_b.py"], 2),
        ("live_env", ["tests/live_a.py"], 1),
        ("live_env", ["tests/live_b.py"], 1),
    ]

    with pytest.raises(SystemExit) as exc_info:
        st.main(["--run-local", "--jobs", "0"])
    assert exc_info.value.code == 2


def test_content_cache_hit_invalidation_rebase_and_no_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    st_a = "tests/system_tests/a/test_a.py"
    st_b = "tests/system_tests/b/test_b.py"
    repo, git, base_sha = _init_temp_git_repo(
        tmp_path,
        {
            ".gitignore": "/.cache/\n",
            "scripts/st_selection.json": json.dumps(
                {
                    "version": 1,
                    "exempt_prefixes": ["docs/"],
                    "exempt_files": [],
                    "groups": {
                        "a": {"sources": ["corsi/a/"], "replay_e2e": [st_a], "live_env": []},
                        "b": {"sources": ["corsi/b/"], "replay_e2e": [st_b], "live_env": []},
                    },
                }
            ),
            "corsi/a/mod.py": "A = 1\n",
            "corsi/b/mod.py": "B = 1\n",
            "docs/note.md": "hello\n",
            st_a: "import pytest\npytestmark = pytest.mark.replay_e2e\ndef test_a(): pass\n",
            st_b: "import pytest\npytestmark = pytest.mark.replay_e2e\ndef test_b(): pass\n",
        },
    )
    (repo / "corsi/a/mod.py").write_text("A = 2\n", encoding="utf-8")
    (repo / "corsi/b/mod.py").write_text("B = 2\n", encoding="utf-8")
    subprocess.run([git, "commit", "-q", "-am", "c1"], cwd=repo, check=True)
    c1 = st.git_resolve(repo, "HEAD")

    executed: list[str] = []

    def fake_batch(root: Path, targets: list[str], marker: str, jobs: int) -> dict[str, dict[str, object]]:
        executed.extend(targets)
        return {
            target: {"target": target, "status": "passed", "passed": 1, "failed": 0, "errors": 0, "skipped": 0, "note": "-"}
            for target in targets
        }

    monkeypatch.setattr(st, "ROOT", repo)
    monkeypatch.setattr(st, "_run_pytest_batch", fake_batch)

    assert st.main(["--run-local", "--base", base_sha, "--head", c1]) == 0
    assert executed == [st_a, st_b]
    cache_path = repo / st.DEFAULT_ST_CACHE_REL
    assert cache_path.is_file()
    out_c1 = capsys.readouterr().out
    assert f"ST Commit: `{c1[:12]}`" in out_c1
    assert f"| `replay_e2e` | `{st_a}` | `1 passed` | - |" in out_c1

    # Editing corsi/b/ only re-runs st_b; st_a hits cache.
    (repo / "corsi/b/mod.py").write_text("B = 3\n", encoding="utf-8")
    subprocess.run([git, "commit", "-q", "-am", "c2"], cwd=repo, check=True)
    c2 = st.git_resolve(repo, "HEAD")
    executed.clear()

    assert st.main(["--run-local", "--base", base_sha, "--head", c2]) == 0
    assert executed == [st_b]
    out_c2 = capsys.readouterr().out
    assert f"| `replay_e2e` | `{st_a}` | `1 passed` | cached ({c1[:12]}) |" in out_c2
    assert f"| `replay_e2e` | `{st_b}` | `1 passed` | - |" in out_c2

    # Editing docs hits both from cache with 0 execution.
    (repo / "docs/note.md").write_text("updated docs\n", encoding="utf-8")
    subprocess.run([git, "commit", "-q", "-am", "c3"], cwd=repo, check=True)
    c3 = st.git_resolve(repo, "HEAD")
    executed.clear()

    assert st.main(["--run-local", "--base", base_sha, "--head", c3]) == 0
    assert executed == []
    out_c3 = capsys.readouterr().out
    assert f"| `replay_e2e` | `{st_a}` | `1 passed` | cached ({c1[:12]}) |" in out_c3
    assert f"| `replay_e2e` | `{st_b}` | `1 passed` | cached ({c2[:12]}) |" in out_c3

    rules = st.load_st_rules(repo)
    changes_c3, _ = st.collect_local_changes(repo, base=base_sha, head=c3)
    plan_c3 = st.build_st_plan(repo, changes_c3, rules)
    assert st.verify_report(plan_c3, out_c3, expected_head_sha=c3).ok is True

    # Amending history (rebase/squash equivalent) keeps 100% cache hit because fingerprints match.
    subprocess.run([git, "commit", "--amend", "-q", "-m", "c3 amended"], cwd=repo, check=True)
    c3_amended = st.git_resolve(repo, "HEAD")
    assert c3_amended != c3
    executed.clear()
    assert st.main(["--run-local", "--base", base_sha, "--head", c3_amended]) == 0
    assert executed == []
    capsys.readouterr()

    # --no-cache forces re-running all targets.
    assert st.main(["--run-local", "--no-cache", "--base", base_sha, "--head", c3_amended]) == 0
    assert executed == [st_a, st_b]


def test_content_cache_retries_only_failed_and_skips_dirty_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    st_a = "tests/system_tests/a/test_a.py"
    st_b = "tests/system_tests/b/test_b.py"
    repo, git, base_sha = _init_temp_git_repo(
        tmp_path,
        {
            ".gitignore": "/.cache/\n",
            "scripts/st_selection.json": json.dumps(
                {
                    "version": 1,
                    "exempt_prefixes": ["docs/"],
                    "exempt_files": [],
                    "groups": {
                        "a": {"sources": ["corsi/a/"], "replay_e2e": [st_a], "live_env": []},
                        "b": {"sources": ["corsi/b/"], "replay_e2e": [st_b], "live_env": []},
                    },
                }
            ),
            "corsi/a/mod.py": "A = 1\n",
            "corsi/b/mod.py": "B = 1\n",
            st_a: "import pytest\npytestmark = pytest.mark.replay_e2e\ndef test_a(): pass\n",
            st_b: "import pytest\npytestmark = pytest.mark.replay_e2e\ndef test_b(): pass\n",
        },
    )
    (repo / "corsi/a/mod.py").write_text("A = 2\n", encoding="utf-8")
    (repo / "corsi/b/mod.py").write_text("B = 2\n", encoding="utf-8")
    subprocess.run([git, "commit", "-q", "-am", "c1"], cwd=repo, check=True)
    c1 = st.git_resolve(repo, "HEAD")

    state: dict[str, object] = {"fail_b": True, "executed": []}

    def fake_batch(root: Path, targets: list[str], marker: str, jobs: int) -> dict[str, dict[str, object]]:
        executed_list = state["executed"]
        assert isinstance(executed_list, list)
        executed_list.extend(targets)
        out: dict[str, dict[str, object]] = {}
        for target in targets:
            if target == st_b and state["fail_b"]:
                out[target] = {
                    "target": target,
                    "status": "failed",
                    "passed": 0,
                    "failed": 1,
                    "errors": 0,
                    "skipped": 0,
                    "note": "-",
                }
            else:
                out[target] = {
                    "target": target,
                    "status": "passed",
                    "passed": 1,
                    "failed": 0,
                    "errors": 0,
                    "skipped": 0,
                    "note": "-",
                }
        return out

    monkeypatch.setattr(st, "ROOT", repo)
    monkeypatch.setattr(st, "_run_pytest_batch", fake_batch)

    assert st.main(["--run-local", "--base", base_sha, "--head", c1]) == 1
    assert state["executed"] == [st_a, st_b]
    cache_before = json.loads((repo / st.DEFAULT_ST_CACHE_REL).read_text(encoding="utf-8"))
    assert f"replay_e2e::{st_a}" in cache_before["entries"]
    assert f"replay_e2e::{st_b}" not in cache_before["entries"]
    capsys.readouterr()

    state["fail_b"] = False
    state["executed"] = []
    assert st.main(["--run-local", "--base", base_sha, "--head", c1]) == 0
    assert state["executed"] == [st_b]
    out_retry = capsys.readouterr().out
    assert f"| `replay_e2e` | `{st_a}` | `1 passed` | - |" in out_retry
    assert f"| `replay_e2e` | `{st_b}` | `1 passed` | - |" in out_retry

    # Dirty working-tree run must neither read cache nor corrupt saved cache entries.
    saved_cache_text = (repo / st.DEFAULT_ST_CACHE_REL).read_text(encoding="utf-8")
    (repo / "corsi/b/mod.py").write_text("B = 999\n", encoding="utf-8")
    state["fail_b"] = True
    state["executed"] = []
    assert st.main(["--run-local", "--base", base_sha]) == 1
    assert state["executed"] == [st_a, st_b]
    assert (repo / st.DEFAULT_ST_CACHE_REL).read_text(encoding="utf-8") == saved_cache_text
    capsys.readouterr()

    # Restoring clean tree restores 100% cache hit.
    subprocess.run([git, "checkout", "--", "corsi/b/mod.py"], cwd=repo, check=True)
    state["executed"] = []
    assert st.main(["--run-local", "--base", base_sha]) == 0
    assert state["executed"] == []


def test_content_cache_live_env_reuse_and_invalidation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    st_a = "tests/system_tests/a/test_a.py"
    st_live_replay = "tests/system_tests/live/test_live_replay.py"
    st_live = "tests/system_tests/live/test_live.py"
    repo, git, base_sha = _init_temp_git_repo(
        tmp_path,
        {
            ".gitignore": "/.cache/\n",
            "scripts/st_selection.json": json.dumps(
                {
                    "version": 1,
                    "exempt_prefixes": ["docs/"],
                    "exempt_files": [],
                    "groups": {
                        "a": {"sources": ["corsi/a/"], "replay_e2e": [st_a], "live_env": []},
                        "live": {"sources": ["corsi/live/"], "replay_e2e": [st_live_replay], "live_env": [st_live]},
                    },
                }
            ),
            "corsi/a/mod.py": "A = 1\n",
            "corsi/live/mod.py": "L = 1\n",
            st_a: "import pytest\npytestmark = pytest.mark.replay_e2e\ndef test_a(): pass\n",
            st_live_replay: "import pytest\npytestmark = pytest.mark.replay_e2e\ndef test_lr(): pass\n",
            st_live: "import pytest\npytestmark = pytest.mark.live_env\ndef test_l(): pass\n",
        },
    )
    (repo / "corsi/a/mod.py").write_text("A = 2\n", encoding="utf-8")
    (repo / "corsi/live/mod.py").write_text("L = 2\n", encoding="utf-8")
    subprocess.run([git, "commit", "-q", "-am", "c1"], cwd=repo, check=True)
    c1 = st.git_resolve(repo, "HEAD")

    executed: list[tuple[str, str]] = []

    def fake_batch(root: Path, targets: list[str], marker: str, jobs: int) -> dict[str, dict[str, object]]:
        for target in targets:
            executed.append((target, marker))
        return {
            target: {"target": target, "status": "passed", "passed": 1, "failed": 0, "errors": 0, "skipped": 0, "note": "-"}
            for target in targets
        }

    monkeypatch.setattr(st, "ROOT", repo)
    monkeypatch.setattr(st, "_run_pytest_batch", fake_batch)

    assert st.main(["--run-local", "--include-live", "--base", base_sha, "--head", c1]) == 0
    assert executed == [(st_a, "replay_e2e"), (st_live_replay, "replay_e2e"), (st_live, "live_env")]
    capsys.readouterr()

    # Unaffected commit reuses cached live_env even without --include-live.
    (repo / "corsi/a/mod.py").write_text("A = 3\n", encoding="utf-8")
    subprocess.run([git, "commit", "-q", "-am", "c2"], cwd=repo, check=True)
    c2 = st.git_resolve(repo, "HEAD")
    executed.clear()

    assert st.main(["--run-local", "--base", base_sha, "--head", c2]) == 0
    assert executed == [(st_a, "replay_e2e")]
    out_c2 = capsys.readouterr().out
    assert f"| `live_env` | `{st_live}` | `1 passed` | cached ({c1[:12]}) |" in out_c2

    # Touching corsi/live/ invalidates live_env cache -> falls back to skipped without --include-live.
    (repo / "corsi/live/mod.py").write_text("L = 3\n", encoding="utf-8")
    subprocess.run([git, "commit", "-q", "-am", "c3"], cwd=repo, check=True)
    c3 = st.git_resolve(repo, "HEAD")
    executed.clear()

    assert st.main(["--run-local", "--base", base_sha, "--head", c3, "--skip-live-reason", "no docker daemon"]) == 0
    assert executed == [(st_live_replay, "replay_e2e")]
    out_c3 = capsys.readouterr().out
    assert f"| `live_env` | `{st_live}` | `skipped` | no docker daemon |" in out_c3


def test_content_cache_invalidated_by_core_runtime_infra_and_unmapped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    st_a = "tests/system_tests/a/test_a.py"
    st_core = "tests/system_tests/core/test_core.py"
    repo, git, base_sha = _init_temp_git_repo(
        tmp_path,
        {
            ".gitignore": "/.cache/\n",
            "pyproject.toml": '[tool.pytest.ini_options]\nmarkers = ["replay_e2e", "live_env"]\n',
            "tests/conftest.py": "# root conftest\n",
            "tests/support/helper.py": "HELPER = 1\n",
            "corsi/kernel/core.py": "CORE = 1\n",
            "corsi/substrate/sub.py": "SUB = 1\n",
            "scripts/st_selection.json": json.dumps(
                {
                    "version": 1,
                    "exempt_prefixes": ["docs/"],
                    "exempt_files": [],
                    "groups": {
                        "a": {"sources": ["corsi/a/"], "replay_e2e": [st_a], "live_env": []},
                        "core": {
                            "sources": ["corsi/kernel/", "corsi/substrate/"],
                            "replay_e2e": [st_core],
                            "live_env": [],
                        },
                    },
                }
            ),
            "corsi/a/mod.py": "A = 1\n",
            st_a: "import pytest\npytestmark = pytest.mark.replay_e2e\ndef test_a(): pass\n",
            st_core: "import pytest\npytestmark = pytest.mark.replay_e2e\ndef test_core(): pass\n",
        },
    )
    (repo / "corsi/a/mod.py").write_text("A = 2\n", encoding="utf-8")
    subprocess.run([git, "commit", "-q", "-am", "c1"], cwd=repo, check=True)
    c1 = st.git_resolve(repo, "HEAD")

    executed: list[str] = []

    def fake_batch(root: Path, targets: list[str], marker: str, jobs: int) -> dict[str, dict[str, object]]:
        executed.extend(targets)
        return {
            target: {"target": target, "status": "passed", "passed": 1, "failed": 0, "errors": 0, "skipped": 0, "note": "-"}
            for target in targets
        }

    monkeypatch.setattr(st, "ROOT", repo)
    monkeypatch.setattr(st, "_run_pytest_batch", fake_batch)

    assert st.main(["--run-local", "--base", base_sha, "--head", c1]) == 0
    assert executed == [st_a]

    for shared_file, content in (  # test-lint: allow-loop (sequential cache invalidation in shared git repo)
        ("corsi/kernel/core.py", "CORE = 2\n"),
        ("corsi/substrate/sub.py", "SUB = 2\n"),
        ("tests/conftest.py", "# root conftest updated\n"),
        ("tests/support/helper.py", "HELPER = 2\n"),
        ("pyproject.toml", '[tool.pytest.ini_options]\nmarkers = ["replay_e2e"]\n'),
        ("misc/unmapped.txt", "extra\n"),
    ):
        subprocess.run([git, "checkout", "-q", c1], cwd=repo, check=True)
        subprocess.run([git, "checkout", "-q", "-B", "infra-check"], cwd=repo, check=True)
        target = repo / shared_file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        subprocess.run([git, "add", shared_file], cwd=repo, check=True)
        subprocess.run([git, "commit", "-q", "-m", f"touch {shared_file}"], cwd=repo, check=True)
        executed.clear()
        assert st.main(["--run-local", "--base", base_sha, "--head", st.git_resolve(repo, "HEAD")]) == 0
        assert st_a in executed, f"expected st_a cache invalidation when touching {shared_file}"


def test_real_xdist_batch_runner_records_per_file_counts_and_cli_flags(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\nmarkers = ["replay_e2e", "live_env"]\n',
        encoding="utf-8",
    )
    (tmp_path / "test_pass.py").write_text(
        "import pytest\n"
        "pytestmark = pytest.mark.replay_e2e\n"
        "def test_one():\n    assert 1 == 1\n"
        "def test_two():\n    assert 2 == 2\n",
        encoding="utf-8",
    )
    (tmp_path / "test_mixed.py").write_text(
        "import pytest\n"
        "pytestmark = pytest.mark.replay_e2e\n"
        "def test_ok():\n    assert True\n"
        "def test_fail():\n    assert False, 'boom-trace'\n"
        "@pytest.mark.skip(reason='not ready')\n"
        "def test_skip():\n    pass\n",
        encoding="utf-8",
    )

    records = st._run_pytest_batch(tmp_path, ["test_pass.py", "test_mixed.py"], "replay_e2e", 2)  # noqa: SLF001
    assert records["test_pass.py"] == {
        "target": "test_pass.py",
        "status": "passed",
        "passed": 2,
        "failed": 0,
        "errors": 0,
        "skipped": 0,
        "note": "-",
    }
    assert records["test_mixed.py"] == {
        "target": "test_mixed.py",
        "status": "failed",
        "passed": 1,
        "failed": 1,
        "errors": 0,
        "skipped": 1,
        "note": "-",
    }
    assert "ST batch failed (marker=replay_e2e, jobs=2" in caplog.text
    assert "test_mixed.py::test_fail" in caplog.text
    assert "boom-trace" in caplog.text

    caplog.clear()
    passed_records = st._run_pytest_batch(tmp_path, ["test_pass.py"], "replay_e2e", 1)  # noqa: SLF001
    assert passed_records["test_pass.py"]["status"] == "passed"
    assert caplog.text == ""

    with pytest.raises(SystemExit) as exc_info:
        st.main(["--plan", "--no-cache"])
    assert exc_info.value.code == 2


def test_gitcode_pages_handles_unpaginated_and_repeated_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    full_120 = [{"filename": f"docs/p{i}.md"} for i in range(120)]

    def fake_unpaginated(api_base: str, path: str, token: str) -> list[dict[str, str]]:
        del api_base, token
        calls.append(path)
        return full_120

    monkeypatch.setattr(st, "_gitcode_get", fake_unpaginated)
    assert len(st._gitcode_pages("https://api.example/api/v5", "repos/a/b/pulls/1/files", "tok")) == 120  # noqa: SLF001
    assert len(calls) == 1

    calls.clear()
    same_100 = [{"filename": f"src/p{i}.py"} for i in range(100)]

    def fake_repeated(api_base: str, path: str, token: str) -> list[dict[str, str]]:
        del api_base, token
        calls.append(path)
        return same_100

    monkeypatch.setattr(st, "_gitcode_get", fake_repeated)
    assert len(st._gitcode_pages("https://api.example/api/v5", "repos/a/b/pulls/1/files", "tok")) == 100  # noqa: SLF001
    assert len(calls) == 2

