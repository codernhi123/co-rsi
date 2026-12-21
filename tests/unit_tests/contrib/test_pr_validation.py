import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / ".agents/skills/corsi-contribute/scripts/gitcode.py"


def _load_gitcode_module():
    spec = importlib.util.spec_from_file_location("corsi_contribute_gitcode", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def run_pr(tmp_path, template, command, section, message):
    filenames = {"default": "", "en": ".en", "zh-CN": ".zh-CN"}
    original = ROOT / f".gitcode/PULL_REQUEST_TEMPLATE{filenames[template]}.md"
    body = tmp_path / "body.md"
    body.write_text(original.read_text().replace("\nFixes #\n", f"\n{section}\n"))
    commit = tmp_path / "message"
    commit.write_text(message + "\n\nRefs: #60")
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "pr",
            command,
            "--template",
            template,
            "--repo",
            "example/repo",
            "--source",
            "example/repo",
            "--base",
            "develop",
            "--head",
            "topic",
            "--sha",
            "a" * 40,
            "--title",
            "PR",
            "--issue",
            "60",
            "--body-file",
            str(body),
            "--message-file",
            str(commit),
        ],
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("template", ["default", "en", "zh-CN"])
def test_templates_accept_issue_line(tmp_path, template):
    result = run_pr(tmp_path, template, "preview", "Fixes #60", "fix: prepare local splits")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("section", "message", "error"),
    [
        ("关联 #60。本次修复首次准备失败。", "fix: prepare splits", "Issue 栏"),
        ("Fixes #61", "fix: prepare splits", "--issue"),
        ("Fixes #60", "fix: 修复首次准备", "请使用英文"),
        ("Fixes #60", "fix: prepare splits\n\n修复首次准备。", "请使用英文"),
    ],
)
def test_publish_rejects_invalid_material_before_api(tmp_path, section, message, error):
    result = run_pr(tmp_path, "zh-CN", "publish", section, message)
    assert result.returncode != 0
    assert error in result.stderr


@pytest.mark.parametrize("use_relative_gitdir", [False, True])
def test_load_token_precedence_and_worktree_fallback(tmp_path, monkeypatch, use_relative_gitdir):
    mod = _load_gitcode_module()
    monkeypatch.delenv("GITCODE_TOKEN", raising=False)

    main_repo = tmp_path / "main-repo"
    wt_gitdir = main_repo / ".git/worktrees/wt1"
    wt_gitdir.mkdir(parents=True)
    (wt_gitdir / "commondir").write_text("../..\n", encoding="utf-8")

    main_skill = main_repo / ".agents/skills/corsi-contribute"
    main_skill.mkdir(parents=True)
    (main_skill / ".env").write_text("GITCODE_TOKEN=main-token\n", encoding="utf-8")

    worktree = tmp_path / "elsewhere-wt"
    wt_skill = worktree / ".agents/skills/corsi-contribute"
    wt_skill.mkdir(parents=True)
    gitdir_target = (
        os.path.relpath(wt_gitdir, worktree) if use_relative_gitdir else str(wt_gitdir)
    )
    (worktree / ".git").write_text(f"gitdir: {gitdir_target}\n", encoding="utf-8")

    monkeypatch.setattr(mod, "SKILL_DIR", wt_skill)
    assert mod.load_token() == "main-token"

    (wt_skill / ".env").write_text("GITCODE_TOKEN=wt-token\n", encoding="utf-8")
    assert mod.load_token() == "wt-token"

    monkeypatch.setenv("GITCODE_TOKEN", "env-token")
    assert mod.load_token() == "env-token"

    monkeypatch.delenv("GITCODE_TOKEN", raising=False)
    (wt_skill / ".env").unlink()
    (main_skill / ".env").unlink()
    with pytest.raises(ValueError, match="缺少 GITCODE_TOKEN"):
        mod.load_token()


def test_load_token_skips_submodule_and_bare_commondir(tmp_path, monkeypatch):
    mod = _load_gitcode_module()
    monkeypatch.delenv("GITCODE_TOKEN", raising=False)

    repo = tmp_path / "repo"
    skill = repo / ".agents/skills/corsi-contribute"
    skill.mkdir(parents=True)
    sub_gitdir = tmp_path / "parent/.git/modules/sub"
    sub_gitdir.mkdir(parents=True)
    (repo / ".git").write_text(f"gitdir: {sub_gitdir}\n", encoding="utf-8")

    monkeypatch.setattr(mod, "SKILL_DIR", skill)
    with pytest.raises(ValueError, match="缺少 GITCODE_TOKEN"):
        mod.load_token()

    bare_repo = tmp_path / "bare.git"
    wt_gitdir = bare_repo / "worktrees/wt1"
    wt_gitdir.mkdir(parents=True)
    (wt_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    (bare_repo / ".agents/skills/corsi-contribute").mkdir(parents=True)
    (bare_repo / ".agents/skills/corsi-contribute/.env").write_text("GITCODE_TOKEN=bare-token\n", encoding="utf-8")
    (repo / ".git").write_text(f"gitdir: {wt_gitdir}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="缺少 GITCODE_TOKEN"):
        mod.load_token()


def _publish_args(sha):
    return SimpleNamespace(
        repo="upstream/repo",
        source="fork/repo",
        base="develop",
        head="feat-branch",
        sha=sha,
        title="fix: test",
        issue=["75"],
        close=False,
    )


def _publish_payload():
    return {
        "title": "fix: test",
        "body": "body",
        "base": "develop",
        "head": "fork:feat-branch",
        "squash": True,
        "squash_commit_message": "fix: test\n\nRefs: #75",
        "inner_issue_nums": "75",
        "close_related_issue": False,
    }


def test_publish_accepts_commit_id_without_sha(monkeypatch):
    mod = _load_gitcode_module()
    sha = "a" * 40
    payload = _publish_payload()

    def fake_api(method, path, data=None):
        if method == "GET" and path == "repos/upstream/repo/issues/75":
            return {"number": 75}
        if method == "GET" and path == "repos/fork/repo/branches/feat-branch":
            return {"commit": {"id": sha}}
        if method == "GET" and path.startswith("repos/upstream/repo/pulls?state=open"):
            return []
        if method == "POST" and path == "repos/upstream/repo/pulls":
            return {"number": 44}
        if method == "GET" and path.startswith("repos/upstream/repo/pulls/44/issues"):
            return [{"number": 75}]
        if method == "GET" and path == "repos/upstream/repo/pulls/44":
            return {
                "title": payload["title"],
                "body": payload["body"],
                "close_related_issue": False,
                "squash_commit_message": payload["squash_commit_message"],
                "squash_merge": True,
                "head": {"id": sha},
                "base": {"ref": "develop"},
            }
        raise AssertionError(f"Unexpected API call: {method} {path}")

    monkeypatch.setattr(mod, "api", fake_api)
    mod.publish(_publish_args(sha), payload)


def test_publish_rejects_mismatched_commit_id(monkeypatch):
    mod = _load_gitcode_module()

    def fake_api(method, path, data=None):
        if method == "GET" and path == "repos/upstream/repo/issues/75":
            return {"number": 75}
        if method == "GET" and path == "repos/fork/repo/branches/feat-branch":
            return {"commit": {"id": "b" * 40}}
        raise AssertionError(f"Unexpected API call: {method} {path}")

    monkeypatch.setattr(mod, "api", fake_api)
    with pytest.raises(ValueError, match="源分支已变化"):
        mod.publish(_publish_args("a" * 40), _publish_payload())


def test_pr_preview_st_receipt_gate(tmp_path):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copyfile(ROOT / "scripts/_selection_common.py", repo / "scripts/_selection_common.py")
    shutil.copyfile(ROOT / "scripts/select_st.py", repo / "scripts/select_st.py")
    st_file = "tests/system_tests/pkg/test_pkg.py"
    (repo / "scripts/st_selection.json").write_text(
        json.dumps(
            {
                "version": 1,
                "exempt_prefixes": ["docs/", ".gitcode/", ".agents/", "scripts/"],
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
        encoding="utf-8",
    )
    (repo / ".gitcode").mkdir()
    shutil.copyfile(
        ROOT / ".gitcode/PULL_REQUEST_TEMPLATE.zh-CN.md",
        repo / ".gitcode/PULL_REQUEST_TEMPLATE.zh-CN.md",
    )
    script_dest = repo / ".agents/skills/corsi-contribute/scripts/gitcode.py"
    script_dest.parent.mkdir(parents=True)
    shutil.copyfile(SCRIPT, script_dest)
    (repo / "src/pkg").mkdir(parents=True)
    (repo / "src/pkg/mod.py").write_text("VAL = 1\n", encoding="utf-8")
    (repo / "tests/system_tests/pkg").mkdir(parents=True)
    (repo / st_file).write_text(
        "import pytest\npytestmark = pytest.mark.replay_e2e\ndef test_ok():\n    assert True\n",
        encoding="utf-8",
    )

    git_prefix = [
        "git",
        "-C",
        str(repo),
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.org",
        "-c",
        "commit.gpgsign=false",
    ]
    subprocess.run([*git_prefix, "init", "-q"], check=True)
    subprocess.run([*git_prefix, "symbolic-ref", "HEAD", "refs/heads/develop"], check=True)
    subprocess.run([*git_prefix, "add", "."], check=True)
    subprocess.run([*git_prefix, "commit", "-q", "-m", "base"], check=True)

    subprocess.run([*git_prefix, "checkout", "-q", "-b", "feat"], check=True)
    (repo / "src/pkg/mod.py").write_text("VAL = 2\n", encoding="utf-8")
    subprocess.run([*git_prefix, "commit", "-q", "-am", "feat edit"], check=True)
    feat_sha = subprocess.run(
        [*git_prefix, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()

    template_text = (repo / ".gitcode/PULL_REQUEST_TEMPLATE.zh-CN.md").read_text(encoding="utf-8")
    base_body = template_text.replace("\nFixes #\n", "\nFixes #75\n")
    body_no_receipt = tmp_path / "body_no_receipt.md"
    body_no_receipt.write_text(base_body, encoding="utf-8")
    msg_file = tmp_path / "message.txt"
    msg_file.write_text("fix: update mod\n\nRefs: #75\n", encoding="utf-8")

    def _run_preview(head_branch, sha, body_path, extra_args=()):
        return subprocess.run(
            [
                sys.executable,
                str(script_dest),
                "pr",
                "preview",
                "--template",
                "zh-CN",
                "--repo",
                "openJiuwen/co-rsi",
                "--source",
                "openJiuwen/co-rsi",
                "--base",
                "develop",
                "--head",
                head_branch,
                "--sha",
                sha,
                "--title",
                "fix: update mod",
                "--issue",
                "75",
                "--body-file",
                str(body_path),
                "--message-file",
                str(msg_file),
                *extra_args,
            ],
            cwd=repo,
            capture_output=True,
            text=True,
        )

    missing = _run_preview("feat", feat_sha, body_no_receipt)
    assert missing.returncode != 0
    assert "关联 ST 报告校验未通过" in missing.stderr

    receipt_proc = subprocess.run(
        [
            sys.executable,
            str(repo / "scripts/select_st.py"),
            "--run-local",
            "--base",
            "develop",
            "--head",
            feat_sha,
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    body_with_receipt = tmp_path / "body_with_receipt.md"
    body_with_receipt.write_text(base_body + "\n\n" + receipt_proc.stdout, encoding="utf-8")
    valid = _run_preview("feat", feat_sha, body_with_receipt)
    assert valid.returncode == 0, valid.stderr

    skipped = _run_preview("feat", feat_sha, body_no_receipt, extra_args=("--skip-st-check",))
    assert skipped.returncode == 0, skipped.stderr

    subprocess.run([*git_prefix, "checkout", "-q", "-b", "docs-only", "develop"], check=True)
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs/note.md").write_text("# Doc only\n", encoding="utf-8")
    subprocess.run([*git_prefix, "add", "docs/note.md"], check=True)
    subprocess.run([*git_prefix, "commit", "-q", "-m", "doc edit"], check=True)
    docs_sha = subprocess.run(
        [*git_prefix, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    exempt_ok = _run_preview("docs-only", docs_sha, body_no_receipt)
    assert exempt_ok.returncode == 0, exempt_ok.stderr
