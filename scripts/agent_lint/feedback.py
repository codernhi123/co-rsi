"""Collect repository diagnostics at Stop."""

import fcntl
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def is_antigravity(event):
    return "hookEventName" in event


def stop_reply(event, reason):
    return {"decision": "continue" if is_antigravity(event) else "block", "reason": reason}


def python_diagnostic(root, paths):
    import python_rules

    files = sorted(p.relative_to(root) for p in paths if p.suffix == ".py" and p.is_file() and not p.is_symlink())
    if not files:
        return ""
    executable = Path(sys.executable).with_name("ruff")
    ruff = str(executable) if executable.is_file() else shutil.which("ruff")
    if not ruff:
        return "找不到 Ruff，请安装项目的开发依赖。"
    parts = []
    result = subprocess.run(
        [ruff, "check", "--no-fix", "--output-format=concise", "--", *files], cwd=root, capture_output=True, text=True,
    )
    if result.returncode:
        text = (result.stdout + result.stderr).strip()
        if text:
            parts.append(text)
    parts.extend(python_rules.check_files(root, files, diff_only=True))
    parts.extend(python_rules.plr6301_diagnostics(root, ruff, files))
    return "\n".join(parts)


def _rule_diagnostics(root: Path, paths: set[Path]) -> list[str]:
    checks = (
        ("scripts/ut_selection.json", "scripts/select_ut.py", "UT 选例规则校验失败。"),
        ("scripts/st_selection.json", "scripts/select_st.py", "ST 选例规则校验失败。"),
    )
    has_deleted = any(not p.exists() for p in paths)
    items = []
    for rule_rel, script_rel, fallback in checks:
        rule_file = root / rule_rel
        script_file = root / script_rel
        if rule_file not in paths and not has_deleted:
            continue
        if not rule_file.is_file() or not script_file.is_file():
            continue
        result = subprocess.run(
            [sys.executable, script_rel, "--check-rules", "--light"],
            cwd=root,
            capture_output=True,
            text=True,
        )
        if result.returncode:
            items.append(result.stderr.strip() or result.stdout.strip() or fallback)
    return items


def _direct_st_files(root: Path, paths: set[Path]) -> list[str]:
    tests = []
    st_root = root / "tests/system_tests"
    for path in paths:
        if not path.is_relative_to(st_root):
            continue
        if not (path.match("test_*.py") or path.match("*_test.py")):
            continue
        if path.is_file() and path.resolve() == path:
            tests.append(str(path.relative_to(root)))
    return sorted(tests)


def _mapped_st_hint(root: Path, direct_tests: list[str]) -> str:
    checker = root / "scripts/select_st.py"
    rules = root / "scripts/st_selection.json"
    if not checker.is_file() or not rules.is_file():
        return ""
    result = subprocess.run(
        [sys.executable, str(checker), "--plan", "--json"],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if result.returncode == 7:
        return (result.stderr or result.stdout).strip() or "ST 选例规则校验失败。"
    if result.returncode:
        return ""
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return ""
    direct = set(direct_tests)
    targets = [
        target
        for target in [*data.get("replay_e2e_local", []), *data.get("live_env", [])]
        if target not in direct
    ]
    if not targets:
        return ""
    return (
        f"改动命中关联 ST（{', '.join(targets)}），提交 PR 前请运行生成 ST 报告：\n"
        "uv run python scripts/select_st.py --run-local --base upstream/develop --head HEAD"
    )


def handle(event):
    if event.get("stop_hook_active") or event.get("continuationActive"):
        return {}
    reason = event.get("terminationReason")
    if reason and reason != "NO_TOOL_CALL":
        return {}
    from check import ROOT, changed

    paths = changed(
        ROOT,
        "*.md",
        "*.py",
        "scripts/ut_selection.json",
        "scripts/st_selection.json",
        "tests/system_tests/",
    )
    messages = _rule_diagnostics(ROOT, paths)
    session = event.get("conversationId") or event["session_id"]
    messages.extend(document_and_example_diagnostics(session, {p for p in paths if p.suffix == ".md"}))
    diagnostic = python_diagnostic(ROOT, paths)
    if diagnostic:
        messages.append(diagnostic)
    tests = _direct_st_files(ROOT, paths)
    st_hint = _mapped_st_hint(ROOT, tests)
    if st_hint and st_hint not in messages:
        messages.append(st_hint)
    if tests:
        command = shlex.join(["uv", "run", "--all-extras", "pytest", "--", *tests])
        messages.append(f"本地验证变更的 ST，并说明运行结果或环境缺口：\n{command}")
    return stop_reply(event, "\n".join(messages)) if messages else {}


def managed_document_diagnostics(root, paths):
    validator = root / ".agents/skills/corsi-doc-writing/scripts/validate_document.py"
    if not validator.is_file():
        return []
    docs_root = root / ".agents/agent-docs"
    candidates = []
    for path in sorted(paths):
        if path.suffix != ".md" or not path.is_file() or path.is_symlink():
            continue
        if not path.is_relative_to(docs_root) or path.name == "INDEX.md":
            continue
        if path.is_relative_to(docs_root / "designs" / "testing"):
            continue
        candidates.append(path)
    if not candidates:
        return []
    cmd = [sys.executable, str(validator), "--current-schema"]
    for doc in candidates:
        cmd.extend(["--document", str(doc)])
    result = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
    if result.returncode == 0:
        return []
    output = (result.stderr or result.stdout).strip()
    return [output] if output else ["受管文档元数据校验失败。"]


def document_and_example_diagnostics(session_id, paths):
    from check import (
        ROOT,
        diagnostics,
        example_diagnostics,
        instruction_diagnostics,
        reference_diagnostics,
    )

    session = hashlib.sha256(f"{ROOT}:{session_id}".encode()).hexdigest()
    cache = Path(tempfile.gettempdir()) / f"corsi-agent-lint-{os.getuid()}"
    cache.mkdir(mode=0o700, exist_ok=True)
    state = cache / session
    with (cache / (session + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = json.loads(state.read_text()) if state.exists() else []
        # Recheck previously diagnosed sources, including when the fix touches another file.
        for issue in old:
            if ":" not in issue:
                continue
            cand = issue.split(":", 1)[0]
            if "/" in cand or cand.endswith(".md"):
                paths.add(ROOT / cand)
        # A checker update invalidates entries across working-tree revisions.
        from check import __file__ as checker

        version = hashlib.sha256(Path(checker).read_bytes()).hexdigest()
        parse_file = cache / (session + ".parse")
        try:
            previous_payload = parse_file.read_text()
            saved = json.loads(previous_payload)
        except (FileNotFoundError, ValueError):
            previous_payload = ""
            saved = {}
        parsed = saved.get("entries", {}) if saved.get("version") == version else {}
        issues = diagnostics(ROOT, paths, parsed) if paths else []
        issues.extend(reference_diagnostics(ROOT, paths or None))
        issues.extend(instruction_diagnostics(ROOT))
        issues.extend(managed_document_diagnostics(ROOT, paths))
        issues.extend(example_diagnostics(ROOT))
        payload = json.dumps({"version": version, "entries": parsed})
        if previous_payload != payload:
            with tempfile.NamedTemporaryFile(mode="w", dir=cache, delete=False) as f:
                f.write(payload)
            os.replace(f.name, parse_file)
        if old == issues:
            return []
        if issues:
            with tempfile.NamedTemporaryFile(mode="w", dir=cache, delete=False) as f:
                json.dump(issues, f)
            os.replace(f.name, state)
        else:
            state.unlink(missing_ok=True)
    return [issue for issue in issues if issue not in old]


if __name__ == "__main__":
    event = json.load(sys.stdin)
    try:
        result = handle(event)
    except Exception as exc:
        result = stop_reply(event, f"Stop 检查未完成：{exc}")
    json.dump(result, sys.stdout, ensure_ascii=False)
