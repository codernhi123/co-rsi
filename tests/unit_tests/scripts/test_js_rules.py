# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for diff-aware JavaScript CodeCheck rules (zero real Node.js dependency)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.agent_lint import js_rules
from tests.support.paths import git_executable

ROOT = Path(__file__).resolve().parents[3]


def _init_repo(tmp_path: Path) -> None:
    subprocess.run([git_executable(), "init", "-q", tmp_path], check=True)
    subprocess.run([git_executable(), "-C", tmp_path, "config", "user.name", "test"], check=True)
    subprocess.run([git_executable(), "-C", tmp_path, "config", "user.email", "test@example.org"], check=True)
    subprocess.run([git_executable(), "-C", tmp_path, "config", "commit.gpgsign", "false"], check=True)


def _commit_all(tmp_path: Path, message: str = "init") -> None:
    subprocess.run([git_executable(), "-C", tmp_path, "add", "."], check=True)
    subprocess.run([git_executable(), "-C", tmp_path, "commit", "-qm", message], check=True)


def _write(tmp_path: Path, rel: str, content: str) -> Path:
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _rule_codes(issues: list[str]) -> list[str]:
    codes: list[str] = []
    for issue in issues:
        parts = issue.split(": ", 2)
        if len(parts) >= 2:
            codes.append(parts[-1].split(" ", 1)[0])
    return codes


@pytest.mark.unit
@pytest.mark.parametrize(  # test-lint: allow-large-table (JS rule catalog completeness sweep)
    ("code", "expected_rule"),
    [
        ("\tconst x = 1;\n", "JS.FMT.2.1"),
        ("const trailing = 1;  \n", "JS.FMT.2.9"),
        (f"const veryLongValue = {'1 + ' * 35}0;\n", "JS.FMT.2.2"),
        ("if (ok) return;\n", "JS.FMT.2.5"),
        ("if (ok) { doA(); } else { doB(); }\n", "JS.FMT.2.5"),
        ("while (running) step();\n", "JS.FMT.2.5"),
        ("const first = 1, second = 2;\n", "JS.FMT.2.8"),
        ("let a = 1; b = 2;\n", "JS.FMT.2.8"),
        ("var legacy = 1;\n", "JS.CODE.3.1"),
        ("const flag = new Boolean(false);\n", "JS.CODE.3.3"),
        ("const num = new Number(1);\n", "JS.CODE.3.3"),
        ("const text = new String('a');\n", "JS.CODE.3.3"),
        ("with (obj) {\n  run();\n}\n", "JS.CODE.3.4"),
        ("/*@cc_on @*/\n", "JS.CODE.3.6"),
        ("Array.prototype.foo = function() {};\n", "JS.CODE.3.7"),
        ("Object.prototype['bar'] = 1;\n", "JS.CODE.3.7"),
        ("const has = obj.hasOwnProperty('a');\n", "JS.CODE.3.8"),
        ("const isProto = a.isPrototypeOf(b);\n", "JS.CODE.3.8"),
        ("const proto = obj.__proto__;\n", "JS.CODE.3.9"),
        ("const proto2 = obj['__proto__'];\n", "JS.CODE.3.9"),
        ("const fn = new Function('return 1');\n", "JS.CODE.3.10"),
        ("const out = eval('1 + 1');\n", "JS.CODE.3.10"),
        ("const list = new Array(1, 2);\n", "JS.CODE.3.15"),
        ("const map = new Object();\n", "JS.CODE.3.15"),
    ],
)
def test_js_rules_catch_violations(tmp_path: Path, code: str, expected_rule: str) -> None:
    rel = Path("corsi/lab/static/sample.js")
    _write(tmp_path, rel.as_posix(), code)
    issues = js_rules.check_js_file(tmp_path, rel, diff_only=False)
    assert expected_rule in _rule_codes(issues), f"Expected {expected_rule} in {issues}"


@pytest.mark.unit
def test_js_rules_allow_compliant_code_and_exemptions(tmp_path: Path) -> None:
    rel = Path("corsi/lab/static/clean.js")
    content = "\n".join(
        [
            "// var inside comment and eval('x') should be ignored",
            "/* new Array() and with (x) inside block comment */",
            "// https://example.com/" + "a" * 130,
            "const msg = 'var with (x) eval(1) new Array() obj.__proto__';",
            "const has = Object.prototype.hasOwnProperty.call(msg, 'length');",
            "const proto = Object.getPrototypeOf(msg);",
            "const own = {}.propertyIsEnumerable.call(msg, 'length');",
            "for (let i = 0, j = 1; i < 3; i += 1) {",
            "  console.log(i, j);",
            "}",
            "const pattern = /var|eval\\(|__proto__/;",
            "const nested = `prefix ${Object.getPrototypeOf({})}`;",
            "const literalArr = [1, 2];",
            "const literalObj = {};",
            "const err = new Error('" + "x" * 130 + "');",
            "",
        ]
    )
    _write(tmp_path, rel.as_posix(), content)
    assert js_rules.check_js_file(tmp_path, rel, diff_only=False) == []


@pytest.mark.unit
def test_template_interpolation_still_checked(tmp_path: Path) -> None:
    rel = Path("corsi/lab/static/template.js")
    _write(tmp_path, rel.as_posix(), "const text = `val=${eval('1')}`;\n")
    issues = js_rules.check_js_file(tmp_path, rel, diff_only=False)
    assert "JS.CODE.3.10" in _rule_codes(issues)


@pytest.mark.unit
def test_inline_suppression_comments(tmp_path: Path) -> None:
    rel = Path("corsi/lab/static/suppress.js")
    content = (
        "var allowed = 1; // js-lint-disable-line JS.CODE.3.1\n"
        "// js-lint-disable-next-line JS.CODE.3.10\n"
        "const value = eval('1');\n"
        "var blocked = 2;\n"
    )
    _write(tmp_path, rel.as_posix(), content)
    issues = js_rules.check_js_file(tmp_path, rel, diff_only=False)
    assert len(issues) == 1
    assert "suppress.js:4: JS.CODE.3.1" in issues[0]


@pytest.mark.unit
def test_test_js_skips_format_rules_but_checks_tabs_and_code_rules(tmp_path: Path) -> None:
    rel = Path("tests/plugins/rsi_lab/sample.cjs")
    content = (
        "if (ok) assert.ok(true);\n"
        "const a = 1, b = 2;\n"
        "\tconst tabbed = 1;\n"
        "var bad = 2;\n"
    )
    _write(tmp_path, rel.as_posix(), content)
    codes = _rule_codes(js_rules.check_js_file(tmp_path, rel, diff_only=False))
    assert "JS.FMT.2.5" not in codes
    assert "JS.FMT.2.8" not in codes
    assert "JS.FMT.2.1" in codes
    assert "JS.CODE.3.1" in codes


@pytest.mark.unit
def test_diff_only_checks_only_modified_lines(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    rel = Path("corsi/lab/static/diff.js")
    _write(tmp_path, rel.as_posix(), "var oldLegacy = 1;\nconst ok = 2;\n")
    _commit_all(tmp_path)
    _write(tmp_path, rel.as_posix(), "var oldLegacy = 1;\nconst ok = 2;\nvar added = 3;\n")
    issues = js_rules.check_js_file(tmp_path, rel, diff_only=True, base="HEAD")
    assert len(issues) == 1
    assert "diff.js:3: JS.CODE.3.1" in issues[0]


@pytest.mark.unit
def test_node_syntax_diagnostics_with_stub_and_missing(tmp_path: Path) -> None:
    rel = Path("corsi/lab/static/app.js")
    _write(tmp_path, rel.as_posix(), "const ok = 1;\n")

    missing_issues = js_rules.node_syntax_diagnostics(tmp_path, [rel], node="")
    assert missing_issues and missing_issues[0].startswith("JS_NODE_MISSING")

    stub_ok = _write(tmp_path, "stub_node_ok.py", f"#!{sys.executable}\nimport sys\nsys.exit(0)\n")
    stub_ok.chmod(0o755)
    assert js_rules.node_syntax_diagnostics(tmp_path, [rel], node=str(stub_ok)) == []

    stub_fail = _write(
        tmp_path,
        "stub_node_fail.py",
        f"#!{sys.executable}\nimport sys\nsys.stderr.write('SyntaxError: Unexpected token\\n')\nsys.exit(1)\n",
    )
    stub_fail.chmod(0o755)
    failed = js_rules.node_syntax_diagnostics(tmp_path, [rel], node=str(stub_fail))
    assert len(failed) == 1
    assert "JS.SYNTAX SyntaxError: Unexpected token" in failed[0]


@pytest.mark.unit
def test_frontend_asset_diagnostics_detects_missing_and_manifest_drift(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "corsi/lab/static/index.html",
        (
            '<link rel="icon" href="data:image/svg+xml,foo" />'
            '<link rel="stylesheet" href="./fonts.css?v=1" />'
            '<script src="./host-bridge.js?v=1"></script>'
            '<script src="./missing.js?v=1"></script>'
        ),
    )
    _write(tmp_path, "corsi/lab/static/fonts.css", "")
    _write(tmp_path, "corsi/lab/static/standalone-bridge.js", "")
    _write(tmp_path, "plugins/rsi-lab/frontend/dist/host-bridge.js", "")
    _write(
        tmp_path,
        "plugins/rsi-lab/deploy.py",
        'REQUIRED_FILES = (\n    "frontend/dist/host-bridge.js",\n    "frontend/dist/missing.js",\n)\n',
    )
    issues = js_rules.frontend_asset_diagnostics(tmp_path)
    assert any("FE_ASSET_MISSING" in item and "missing.js" in item for item in issues)
    assert any("FE_DEPLOY_MANIFEST" in item and "frontend/dist/fonts.css" in item for item in issues)


@pytest.mark.unit
def test_real_repository_frontend_assets_pass() -> None:
    assert js_rules.frontend_asset_diagnostics(ROOT) == []


@pytest.mark.unit
def test_generated_bundles_skip_style_rules_but_keep_node_syntax_check(tmp_path: Path) -> None:
    rel = Path("corsi/lab/static/app.js")
    _write(tmp_path, rel.as_posix(), "var legacy = 1; if (legacy) return;\t  \n")
    assert js_rules.check_js_file(tmp_path, rel, diff_only=False) == []

    stub_fail = _write(
        tmp_path,
        "stub_node_fail.py",
        f"#!{sys.executable}\nimport sys\nsys.stderr.write('SyntaxError: bad bundle\\n')\nsys.exit(1)\n",
    )
    stub_fail.chmod(0o755)
    issues = js_rules.node_syntax_diagnostics(tmp_path, [rel], node=str(stub_fail))
    assert len(issues) == 1
    assert "JS.SYNTAX SyntaxError: bad bundle" in issues[0]


@pytest.mark.unit
def test_bundle_freshness_diagnostics_missing_node_ok_and_stale(tmp_path: Path) -> None:
    assert js_rules.bundle_freshness_diagnostics(tmp_path, node="") == []

    _write(tmp_path, "corsi/lab/frontend/build.mjs", "// stub\n")
    missing = js_rules.bundle_freshness_diagnostics(tmp_path, node="")
    assert missing and missing[0].startswith("JS_NODE_MISSING")

    stub_ok = _write(tmp_path, "bundle_ok.py", f"#!{sys.executable}\nimport sys\nsys.exit(0)\n")
    stub_ok.chmod(0o755)
    assert js_rules.bundle_freshness_diagnostics(tmp_path, node=str(stub_ok)) == []

    stub_stale = _write(
        tmp_path,
        "bundle_stale.py",
        f"#!{sys.executable}\nimport sys\n"
        "sys.stderr.write('FE_BUNDLE_STALE: corsi/lab/static/app.js\\n')\nsys.exit(1)\n",
    )
    stub_stale.chmod(0o755)
    stale = js_rules.bundle_freshness_diagnostics(tmp_path, node=str(stub_stale))
    assert len(stale) == 1
    assert "FE_BUNDLE_STALE" in stale[0]
    assert "app.js" in stale[0]


@pytest.mark.unit
def test_run_biome_check_parses_json_excludes_bundles_and_handles_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(tmp_path, "biome.json", "{}\n")
    _write(tmp_path, "package.json", "{}\n")
    src = Path("corsi/lab/frontend/src/a.js")
    bundle = Path("corsi/lab/static/app.js")
    _write(tmp_path, src.as_posix(), "export const a = 1;\n")
    _write(tmp_path, bundle.as_posix(), "var bundled = 1;\n")

    monkeypatch.setenv("CORSI_BIOME_BIN", "off")
    assert js_rules.find_biome(tmp_path) is None
    assert js_rules.run_biome_check(tmp_path, [src]) == []

    monkeypatch.delenv("CORSI_BIOME_BIN", raising=False)
    missing = js_rules.run_biome_check(tmp_path, [src], biome="")
    assert missing and missing[0].startswith("JS_BIOME_MISSING")

    # Generated bundle alone produces no biome targets and no error.
    assert js_rules.run_biome_check(tmp_path, [bundle], biome="") == []

    stub_biome = _write(
        tmp_path,
        "stub_biome.py",
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "assert 'corsi/lab/static/app.js' not in sys.argv\n"
        "print('Notice: experimental reporter')\n"
        "print(json.dumps({'diagnostics': [{'severity': 'warning', 'category': 'lint/style/noVar', "
        "'message': 'Unexpected var', 'location': {'path': 'corsi/lab/frontend/src/a.js', "
        "'start': {'line': 3, 'column': 1}}}] }))\n"
        "sys.exit(1)\n",
    )
    stub_biome.chmod(0o755)
    issues = js_rules.run_biome_check(tmp_path, [src, bundle], biome=str(stub_biome))
    assert issues == ["corsi/lab/frontend/src/a.js:3: BIOME.lint/style/noVar Unexpected var"]


@pytest.mark.unit
def test_biome_active_delegates_fmt_rules_and_keeps_code_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(tmp_path, "biome.json", "{}\n")
    _write(tmp_path, "package.json", "{}\n")
    src = Path("corsi/lab/frontend/src/sample.js")
    _write(tmp_path, src.as_posix(), "if (true) return;\nvar bad = 1;\n")
    monkeypatch.delenv("CORSI_BIOME_BIN", raising=False)

    captured: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs):
        captured.append(cmd)
        return type("Result", (), {"returncode": 0, "stdout": '{"diagnostics": []}', "stderr": ""})()

    monkeypatch.setattr(js_rules, "find_biome", lambda _root: "/fake/biome")
    monkeypatch.setattr(js_rules.subprocess, "run", fake_run)

    issues = js_rules.run_all_checks(
        tmp_path,
        [src],
        diff_only=False,
        include_node=False,
        include_assets=False,
        include_bundle=False,
        include_biome=True,
    )
    assert captured and "--diagnostic-level=error" in captured[0]
    assert not any("JS.FMT." in item for item in issues)
    assert any("JS.CODE.3.1" in item for item in issues)

    # Out-of-scope file keeps JS.FMT.* checks even when Biome is active.
    outside = Path("examples/demo/app.js")
    _write(tmp_path, outside.as_posix(), "if (true) return;\n")
    outside_issues = js_rules.run_all_checks(
        tmp_path,
        [outside],
        diff_only=False,
        include_node=False,
        include_assets=False,
        include_bundle=False,
        include_biome=True,
    )
    assert any("JS.FMT.2.5" in item for item in outside_issues)

    # Missing Biome with biome.json present (even without package.json) reports JS_BIOME_MISSING
    # and does NOT suppress JS.FMT.* fallback.
    (tmp_path / "package.json").unlink()
    monkeypatch.setattr(js_rules, "find_biome", lambda _root: None)
    missing_issues = js_rules.run_all_checks(
        tmp_path,
        [src],
        diff_only=False,
        include_node=False,
        include_assets=False,
        include_bundle=False,
        include_biome=True,
    )
    assert any("JS_BIOME_MISSING" in item for item in missing_issues)
    assert any("JS.FMT.2.5" in item for item in missing_issues)


@pytest.mark.unit
def test_biome_scope_includes_frontend_and_plugin_tests(tmp_path: Path) -> None:
    fe_test = Path("tests/frontend/unit/sample.mjs")
    plugin_test = Path("tests/plugins/rsi_lab/unit/sample.mjs")
    _write(tmp_path, fe_test.as_posix(), "export const ok = 1;\n")
    _write(tmp_path, plugin_test.as_posix(), "export const ok = 1;\n")
    assert js_rules._normalize_biome_files(tmp_path, [fe_test, plugin_test]) == [fe_test, plugin_test]
