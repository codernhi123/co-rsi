"""Exercise Codex, Claude, and Antigravity Stop hook configurations against a real worktree."""

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.support.paths import git_executable

ROOT = Path(__file__).resolve().parents[2]


def _install_stub_pylint(directory: Path, body: str | None = None) -> Path:
    stub = directory / ".git/stub-pylint"
    stub.parent.mkdir(parents=True, exist_ok=True)
    script = body or f"#!{sys.executable}\nimport sys\nsys.exit(0)\n"
    stub.write_text(script, encoding="utf-8")
    stub.chmod(0o755)
    return stub


@pytest.fixture
def project(tmp_path):
    shutil.copytree(
        ROOT / "scripts/agent_lint",
        tmp_path / "scripts/agent_lint",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    for config in (".codex/hooks.json", ".claude/settings.json", ".agents/hooks.json"):
        dest = tmp_path / config
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / config, dest)
    subprocess.run([git_executable(), "init", "-q", tmp_path], check=True)
    _install_stub_pylint(tmp_path)
    shutil.copyfile(ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    target = tmp_path / "AGENTS.md"
    target.write_text("## 当前章节\n")
    skill = tmp_path / ".agents/skills/example"
    skill.mkdir(parents=True)
    (skill / "reference.md").write_text("[说明](../../../AGENTS.md#当前章节)\n")
    subprocess.run([git_executable(), "-C", tmp_path, "add", "."], check=True)
    subprocess.run(
        [
            git_executable(),
            "-C",
            tmp_path,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    return tmp_path


@dataclass(frozen=True)
class Harness:
    name: str
    config: str
    stop_decision: str
    load_hooks: Callable[[Path, str], dict]
    stop_command: Callable[[dict], str]
    make_stop: Callable[[bool], dict]
    session_key: str = "session_id"
    run_subdir: str = ""

    def notify(self, project: Path, event: dict, env: dict[str, str] | None = None) -> dict:
        payload = {**event, "cwd": str(project), self.session_key: project.name}
        command = self.stop_command(self.load_hooks(project, self.config))
        merged_env = {**os.environ, "VIRTUAL_ENV": sys.prefix, "TMPDIR": str(project)}
        stub = project / ".git/stub-pylint"
        if stub.is_file():
            merged_env.setdefault("CORSI_PYLINT_BIN", str(stub))
        if env:
            merged_env.update(env)
        result = subprocess.run(
            command,
            cwd=project / self.run_subdir,
            shell=True,
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=merged_env,
            check=True,
        )
        return json.loads(result.stdout)


CODEX = Harness(
    name="codex",
    config=".codex/hooks.json",
    stop_decision="block",
    load_hooks=lambda project, config: json.loads((project / config).read_text())["hooks"],
    stop_command=lambda hooks: hooks["Stop"][0]["hooks"][0]["command"],
    make_stop=lambda active: {"hook_event_name": "Stop", "stop_hook_active": active},
)

CLAUDE = Harness(
    name="claude",
    config=".claude/settings.json",
    stop_decision="block",
    load_hooks=lambda project, config: json.loads((project / config).read_text())["hooks"],
    stop_command=lambda hooks: hooks["Stop"][0]["hooks"][0]["command"],
    make_stop=lambda active: {"hook_event_name": "Stop", "stop_hook_active": active},
)

ANTIGRAVITY = Harness(
    name="antigravity",
    config=".agents/hooks.json",
    stop_decision="continue",
    load_hooks=lambda project, config: json.loads((project / config).read_text())["agent-lint"],
    stop_command=lambda hooks: hooks["Stop"][0]["command"],
    make_stop=lambda active: {
        "hookEventName": "Stop",
        "terminationReason": "NO_TOOL_CALL",
        "continuationActive": active,
    },
    session_key="conversationId",
    run_subdir=".agents",
)

ALL_HARNESSES = pytest.mark.parametrize("harness", [CODEX, CLAUDE, ANTIGRAVITY], ids=lambda h: h.name)


@ALL_HARNESSES
def test_lint_runs_only_at_stop(project, harness):
    hooks = harness.load_hooks(project, harness.config)
    assert all(
        "agent_lint" not in hook["command"]
        for group in hooks.get("PostToolUse", [])
        for hook in group["hooks"]
    )
    (project / "AGENTS.md").write_text("## 新章节\n")
    stop = harness.make_stop(False)
    reply = harness.notify(project, stop)
    assert reply["decision"] == harness.stop_decision
    assert ".agents/skills/example/reference.md:1 DOC_LINK" in reply["reason"]
    assert harness.notify(project, stop) == {}


@ALL_HARNESSES
def test_stop_finds_shell_deletion_and_cannot_loop(project, harness):
    (project / "AGENTS.md").unlink()
    reply = harness.notify(project, harness.make_stop(False))
    assert reply["decision"] == harness.stop_decision
    assert "DOC_LINK" in reply["reason"]
    assert harness.notify(project, harness.make_stop(True)) == {}


def test_fix_in_referring_document_clears_original_diagnostic(project):
    harness = CODEX
    (project / "AGENTS.md").write_text("## New title\n")
    stop = harness.make_stop(False)
    assert "DOC_LINK" in harness.notify(project, stop)["reason"]
    doc = project / ".agents/skills/example/reference.md"
    doc.write_text("[说明](../../../AGENTS.md#new-title)\n")
    assert harness.notify(project, stop) == {}


def test_html_anchor_and_duplicate_headings(project):
    (project / "AGENTS.md").write_text('<a id="legacy"></a>\n\n## Title\n\n## Title\n')
    doc = project / ".agents/skills/example/reference.md"
    doc.write_text("[old](../../../AGENTS.md#legacy) and [new](../../../AGENTS.md#title-1)\n")
    result = subprocess.run([sys.executable, project / "scripts/agent_lint/check.py"], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout


def test_cached_stop_detects_second_edit_and_new_referrer(project):
    harness = CLAUDE
    stop = harness.make_stop(False)
    target = project / "AGENTS.md"
    assert harness.notify(project, stop) == {}
    target.write_text("## 新的章节\n")
    assert "reference.md" in harness.notify(project, stop)["reason"]
    assert harness.notify(project, stop) == {}
    target.write_text("## 当前章节\n")
    assert harness.notify(project, stop) == {}
    new = project / ".agents/skills/example/new.md"
    new.write_text("[new](../../../AGENTS.md#absent)\n")
    assert "new.md" in harness.notify(project, stop)["reason"]


def test_stop_lists_local_st_and_preserves_document_diagnostics(project):
    from shlex import split

    harness = ANTIGRAVITY
    directory = project / "tests/system_tests"
    directory.mkdir(parents=True)
    selected = directory / "test_with space.py"
    selected.touch()
    (directory / "helper.py").touch()
    (project / "AGENTS.md").unlink()
    message = harness.notify(project, harness.make_stop(False))["reason"]
    assert "DOC_LINK" in message
    assert split(message.splitlines()[-1]) == [
        "uv",
        "run",
        "--all-extras",
        "pytest",
        "--",
        str(selected.relative_to(project)),
    ]
    assert harness.notify(project, harness.make_stop(True)) == {}


def test_stop_reports_python_line_length_and_accepts_fix(project):
    harness = CODEX
    target = project / "example.py"
    target.write_text("# " + "word " * 25 + "end\n")
    stop = harness.make_stop(False)
    result = harness.notify(project, stop)
    assert result["decision"] == harness.stop_decision
    assert "example.py:1:121" in result["reason"]
    target.write_text("# short comment\n")
    assert harness.notify(project, stop) == {}


def test_example_lint_reports_broken_entries(project):
    harness = CLAUDE
    case = project / "examples/demo"
    case.mkdir(parents=True)
    (case / "recipe.yaml").write_text("runner: unknown\n")
    (case.parent / "README.md").write_text("[demo](demo/README.md)\n")
    catalog = project / "corsi/application/catalog/catalog.yaml"
    catalog.parent.mkdir(parents=True)
    catalog.write_text(
        "configurations:\n  demo: examples/demo/missing.yaml\nartifacts:\n  demo: examples/demo/recipe.yaml\n"
    )
    runner = Path("corsi/lab/tools/rsi_lab_cannbench.py")
    (project / runner.parent).mkdir(parents=True)
    shutil.copyfile(ROOT / runner, project / runner)
    subprocess.run([git_executable(), "-C", project, "add", "examples"], check=True)
    command = [sys.executable, project / "scripts/agent_lint/check.py"]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 1
    for diagnostic in ("EXAMPLE_README", "EXAMPLE_INDEX", "configurations.demo", "未知 runner"):
        assert diagnostic in result.stdout
    (case / "recipe.yaml").rename(project / "recipe.yaml")
    result = subprocess.run(command, capture_output=True, text=True)
    assert "EXAMPLE_README" not in result.stdout
    assert "EXAMPLE_INDEX" in result.stdout
    catalog.write_text("configurations:\n  demo: a.yaml\n  demo: b.yaml\nartifacts: {}\n")
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 1 and "重复的登记名：demo" in result.stdout
    shutil.copyfile(ROOT / "scripts/_selection_common.py", project / "scripts/_selection_common.py")
    shutil.copyfile(ROOT / "scripts/select_ut.py", project / "scripts/select_ut.py")
    (project / "scripts/ut_selection.json").write_text("invalid")
    (project / "AGENTS.md").unlink()
    stop = harness.make_stop(False)
    message = harness.notify(project, stop)["reason"]
    for expected in ("ut_selection.json", "DOC_LINK", "重复的登记名"):
        assert expected in message
    catalog.write_text("{}")
    assert "configurations 需要" in harness.notify(project, stop)["reason"]


def test_stop_hints_mapped_st_and_validates_st_rules(project):
    harness = ANTIGRAVITY
    shutil.copyfile(ROOT / "scripts/_selection_common.py", project / "scripts/_selection_common.py")
    shutil.copyfile(ROOT / "scripts/select_st.py", project / "scripts/select_st.py")
    st_file = "tests/system_tests/pkg/test_pkg.py"
    (project / "tests/system_tests/pkg").mkdir(parents=True)
    (project / st_file).write_text(
        "import pytest\npytestmark = pytest.mark.replay_e2e\ndef test_ok():\n    assert True\n"
    )
    (project / "src/pkg").mkdir(parents=True)
    (project / "src/pkg/mod.py").write_text("X = 1\n")
    (project / "scripts/st_selection.json").write_text(
        json.dumps(
            {
                "version": 1,
                "exempt_prefixes": ["scripts/", ".agents/", ".claude/", ".codex/", "tests/unit_tests/"],
                "exempt_files": ["AGENTS.md", "pyproject.toml"],
                "groups": {
                    "pkg": {
                        "sources": ["src/pkg/"],
                        "replay_e2e": [st_file],
                        "live_env": [],
                    }
                },
            }
        )
    )
    git = git_executable()
    subprocess.run([git, "-C", project, "add", "."], check=True)
    subprocess.run(
        [
            git,
            "-C",
            project,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "add st fixture",
        ],
        check=True,
    )

    (project / "src/pkg/mod.py").write_text("X = 2\n")
    stop = harness.make_stop(False)
    message = harness.notify(project, stop)["reason"]
    assert st_file in message
    assert "select_st.py --run-local" in message

    (project / "scripts/st_selection.json").write_text("invalid")
    rule_message = harness.notify(project, stop)["reason"]
    assert "Rule validation failed" in rule_message or "st_selection.json" in rule_message


def test_stop_rechecks_edited_yaml_and_deleted_recipe(project):
    harness = ANTIGRAVITY
    case = project / "examples/demo"
    case.mkdir(parents=True)
    (case / "README.md").write_text("# Demo")
    (case.parent / "README.md").write_text("[demo](demo/README.md#demo)")
    (case / "manifest.yaml").write_text("recipe: run.yaml")
    recipe = case / "run.yaml"
    recipe.write_text("name: demo")
    catalog = project / "corsi/application/catalog/catalog.yaml"
    catalog.parent.mkdir(parents=True)
    catalog.write_text(
        "configurations:\n  demo: examples/demo/run.yaml\nartifacts:\n  demo: examples/demo/manifest.yaml\n"
    )
    subprocess.run([git_executable(), "-C", project, "add", "examples"], check=True)
    stop = harness.make_stop(False)
    assert harness.notify(project, stop) == {}
    recipe.write_text("name: [")
    assert "configurations.demo" in harness.notify(project, stop)["reason"]
    recipe.write_text("name: demo")
    assert harness.notify(project, stop) == {}
    recipe.unlink()
    assert "artifacts.demo" in harness.notify(project, stop)["reason"]


@pytest.mark.parametrize("reason", ["USER_CANCELED", "TERMINAL_STEP_TYPE"])
def test_antigravity_stop_ignores_non_normal_termination_reasons(project, reason):
    (project / "AGENTS.md").unlink()
    base = ANTIGRAVITY.make_stop(False)
    assert ANTIGRAVITY.notify(project, {**base, "terminationReason": reason}) == {}


def test_fragmentless_link_doc_ref_claude_import_and_skill_meta(project):
    stop = CLAUDE.make_stop(False)
    (project / "AGENTS.md").write_text(
        "[missing](missing.py)\n\n"
        "`S_12_unified-cli.md` `examples/_base/liteagent.yaml` "
        "`corsi.adapters.target.agent_target:AgentTarget`\n"
    )
    (project / "CLAUDE.md").write_text("@OTHER.md\n")
    skill = project / ".agents/skills/example/SKILL.md"
    skill.write_text("---\nname: wrong\ndescription: ''\n---\n")
    subprocess.run([git_executable(), "-C", project, "add", ".agents/skills/example/SKILL.md"], check=True)
    reason = CLAUDE.notify(project, stop)["reason"]
    for expected in (
        "DOC_LINK 本地引用不存在：missing.py",
        "DOC_REF 引用路径不存在：S_12_unified-cli.md",
        "DOC_REF 引用路径不存在：examples/_base/liteagent.yaml",
        "DOC_REF 模块引用不存在：corsi.adapters.target.agent_target:AgentTarget",
        "CLAUDE_IMPORT",
        "SKILL_META",
    ):
        assert expected in reason


def test_layer_diagnostics_blocks_upward_imports(project):
    bad = project / "corsi/substrate/bad_upward.py"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("from corsi.kernel import runtime\n", encoding="utf-8")
    result = subprocess.run([sys.executable, project / "scripts/agent_lint/check.py"], capture_output=True, text=True)
    assert result.returncode == 1
    assert "LAYER_BOUNDARY substrate 层禁止反向引用 corsi.kernel" in result.stdout
    bad.write_text("from corsi.contracts import models\n", encoding="utf-8")
    clean = subprocess.run([sys.executable, project / "scripts/agent_lint/check.py"], capture_output=True, text=True)
    assert clean.returncode == 0


def test_plugin_skill_metadata_check(project):
    stop = CODEX.make_stop(False)
    plugin_skill = project / "plugins/rsi-lab/skills/rsi-lab/SKILL.md"
    plugin_skill.parent.mkdir(parents=True)
    plugin_skill.write_text("---\nname: wrong-name\ndescription: ''\n---\n")
    subprocess.run([git_executable(), "-C", project, "add", "plugins/rsi-lab/skills/rsi-lab/SKILL.md"], check=True)
    test_legacy = project / "tests/test_legacy.py"
    test_legacy.parent.mkdir(parents=True)
    test_legacy.write_text(
        "class TestHelper:\n"
        "    def helper(self, items: list[int], raw: object) -> list[int]:\n"
        "        try:\n"
        "            _ok = type(raw) is not bool\n"
        "        except (TimeoutError, OSError):\n"
        "            _ok = False\n"
        "        return [y for x in items if x > 0 for y in (x, x + 1)]\n"
    )
    reason = CODEX.notify(project, stop)["reason"]
    assert "tests/test_legacy.py" not in reason
    assert "plugins/rsi-lab/skills/rsi-lab/SKILL.md SKILL_META" in reason


def test_stop_runs_validate_document_for_modified_agent_docs(project):
    stop = CLAUDE.make_stop(False)
    shutil.copytree(
        ROOT / ".agents/skills/corsi-doc-writing",
        project / ".agents/skills/corsi-doc-writing",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    bad_spec = project / ".agents/agent-docs/specs/S-99-bad.md"
    bad_spec.parent.mkdir(parents=True)
    bad_spec.write_text("---\nid: wrong\ntype: S\ntitle: Bad\nauthor: null\nauthor_email: null\n---\n")
    subprocess.run([git_executable(), "-C", project, "add", "."], check=True)
    reason = CLAUDE.notify(project, stop)["reason"]
    assert "Document validation failed:" in reason


def test_stop_reports_new_ruff_codecheck_rules(project):
    stop = CLAUDE.make_stop(False)
    prod = project / "src/demo.py"
    prod.parent.mkdir(parents=True)
    prod.write_text(
        '"""Demo module."""\n\n\n'
        "def badName(obj, format: str) -> None:\n"
        "    assert obj is not None\n"
        "    def _nested() -> object:\n"
        "        return obj._secret\n"
        "    try:\n"
        "        _nested()\n"
        "    except Exception:\n"
        "        pass\n"
        "    try:\n"
        "        _nested()\n"
        "    except ValueError:\n"
        "        raise\n"
        "    print(obj)\n"
    )
    test_file = project / "tests/test_demo.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text(
        "def test_ok(obj, format: str) -> None:\n"
        "    assert obj._secret == 1\n"
        "    print(obj)\n"
        "    def _badName() -> None:\n"
        "        for _ in range(1):\n"
        "            try:\n"
        "                pass\n"
        "            except Exception:\n"
        "                continue\n"
        "        try:\n"
        "            obj()\n"
        "        except ValueError:\n"
        "            raise\n"
    )
    reason = CLAUDE.notify(project, stop)["reason"]
    assert "src/demo.py" in reason
    for slug in (
        "builtin-argument-shadowing",
        "blank-lines-before-nested-definition",
        "invalid-function-name",
        "assert",
        "try-except-pass",
        "private-member-access",
        "useless-try-except",
        "print",
    ):
        assert slug in reason
    assert "tests/test_demo.py:8:13: try-except-continue" in reason
    assert "tests/test_demo.py:12:9: useless-try-except" in reason
    assert "tests/test_demo.py:1:18: builtin-argument-shadowing" not in reason
    assert "tests/test_demo.py:2:12: private-member-access" not in reason
    assert "tests/test_demo.py:3:5: print" not in reason


def test_stop_reports_ast_codecheck_rules_and_diff_scoped_plr6301(project):
    stop = CODEX.make_stop(False)
    legacy = project / "src/legacy.py"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(
        "def legacy_type_check(value: object) -> bool:\n"
        "    return type(value) is str\n\n\n"
        "class LegacyWorker:\n"
        "    def old_method(self, value: int) -> int:\n"
        "        return value + 1\n"
    )
    subprocess.run([git_executable(), "-C", project, "add", "src/legacy.py"], check=True)
    subprocess.run(
        [
            git_executable(),
            "-C",
            project,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "add legacy",
        ],
        check=True,
    )
    legacy.write_text(
        legacy.read_text()
        + "\n    def new_method(self, value: int) -> int:\n"
        "        return value * 2\n\n\n"
        "def new_code(items: list[int], raw: object) -> list[int]:\n"
        "    try:\n"
        "        ok = isinstance(raw, int) and type(raw) is not dict\n"
        "    except (TimeoutError, OSError):\n"
        "        ok = False\n"
        "    _suppressed = type(raw) is str  # noqa: G.TYP.08\n"
        "    clean_multi = [\n"
        "        x\n"
        "        for x in items\n"
        "        if x > 0\n"
        "    ]\n"
        "    too_many = [y for x in clean_multi if x > 0 for y in (x, x + 1)]\n"
        "    multiline_cond = [\n"
        "        x\n"
        "        for x in too_many\n"
        "        if ok\n"
        "        and x > 1\n"
        "    ]\n"
        "    if (item_count := len(items)) > 0:\n"
        "        _bad_slice = multiline_cond[item_count - 1 :]\n"
        "        tail_start = item_count - 1\n"
        "        _clean_slice = multiline_cond[tail_start:]\n"
        "        _dict_ok = [{'k': _clean_slice}]\n"
        "    return multiline_cond\n"
    )
    test_legacy = project / "tests/test_legacy.py"
    test_legacy.parent.mkdir(parents=True)
    test_legacy.write_text(
        "class TestHelper:\n"
        "    def helper(self, items: list[int], raw: object) -> list[int]:\n"
        "        try:\n"
        "            _ok = type(raw) is not bool\n"
        "        except (TimeoutError, OSError):\n"
        "            _ok = False\n"
        "        if (n := len(items)) > 0:\n"
        "            _ = items[n - 1 :]\n"
        "        return [y for x in items if x > 0 for y in (x, x + 1)]\n"
    )
    reason = CODEX.notify(project, stop)["reason"]
    assert "tests/test_legacy.py" not in reason
    assert "src/legacy.py:9:9: no-self-use" in reason
    assert "old_method" not in reason and "src/legacy.py:6:" not in reason
    assert "src/legacy.py:15: G.TYP.08" in reason
    assert "src/legacy.py:2:" not in reason
    assert "src/legacy.py:18:" not in reason
    assert "src/legacy.py:16: G.ERR.09" in reason
    assert "src/legacy.py:24: G.EXP.04" in reason
    assert "src/legacy.py:28: G.EXP.04" in reason
    assert "src/legacy.py:31: G.OPR.04" in reason
    assert "src/legacy.py:32: G.FMT.04" in reason
    assert "src/legacy.py:34:" not in reason and "src/legacy.py:35:" not in reason
    assert "src/legacy.py:19:" not in reason and "src/legacy.py:21:" not in reason


def test_stop_reports_nam_01_const_var_03_and_base_diff(project):
    stop = CODEX.make_stop(False)
    target = project / "src/scope_demo.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "import json\n"
        "legacy_const = json.__name__\n\n\n"
        "def legacy_fn() -> str:\n"
        "    import json\n"
        "    return json.__name__\n"
    )
    subprocess.run([git_executable(), "-C", project, "add", "src/scope_demo.py"], check=True)
    subprocess.run(
        [
            git_executable(),
            "-C",
            project,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "add scope baseline",
        ],
        check=True,
    )
    stub = _install_stub_pylint(
        project,
        f"#!{sys.executable}\n"
        "print(\"src/scope_demo.py:6:4: W0621 (redefined-outer-name): Redefining name 'json' from outer scope\")\n"
        "print(\"src/scope_demo.py:15:11: W0621 (redefined-outer-name): Redefining name 'json' from outer scope\")\n"
        "print(\"src/scope_demo.py:16:4: W0621 (redefined-outer-name): Redefining name 'legacy_const'\")\n"
        "print(\"src/scope_demo.py:26:4: W0621 (redefined-outer-name): Redefining name 'json' from outer scope\")\n",
    )
    target.write_text(
        target.read_text()
        + "\nGOOD_FLAG = True\n"
        "factory = object()\n"
        "bad_flag = True\n"
        "suppressed_flag = False  # noqa: G.NAM.01\n\n\n"
        "def new_fn(json: str) -> None:\n"
        "    legacy_const = json\n"
        "    _ = legacy_const\n\n\n"
        "def allow_global() -> None:\n"
        "    global legacy_const\n"
        "    legacy_const = 'updated'\n\n\n"
        "def suppressed_shadow() -> object:\n"
        "    import json  # noqa: G.VAR.03\n"
        "    return json\n"
    )
    reason = CODEX.notify(project, stop)["reason"]
    assert "src/scope_demo.py:11: G.NAM.01" in reason
    assert "src/scope_demo.py:15: G.VAR.03" in reason
    assert "src/scope_demo.py:16: G.VAR.03" in reason
    for ignored in (
        "src/scope_demo.py:2: G.",
        "src/scope_demo.py:6: G.",
        "src/scope_demo.py:9: G.",
        "src/scope_demo.py:10: G.",
        "src/scope_demo.py:12: G.",
        "src/scope_demo.py:22: G.",
        "src/scope_demo.py:26: G.",
    ):
        assert ignored not in reason

    subprocess.run([git_executable(), "-C", project, "add", "src/scope_demo.py"], check=True)
    subprocess.run(
        [
            git_executable(),
            "-C",
            project,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "add violations",
        ],
        check=True,
    )
    base_result = subprocess.run(
        [
            sys.executable,
            project / "scripts/agent_lint/python_rules.py",
            "--changed-lines",
            "--base",
            "HEAD~1",
            "src/scope_demo.py",
        ],
        cwd=project,
        env={**os.environ, "CORSI_PYLINT_BIN": str(stub)},
        capture_output=True,
        text=True,
    )
    assert base_result.returncode == 1
    assert "src/scope_demo.py:11: G.NAM.01" in base_result.stdout
    assert "src/scope_demo.py:15: G.VAR.03" in base_result.stdout
    assert "src/scope_demo.py:16: G.VAR.03" in base_result.stdout
    assert "src/scope_demo.py:2:" not in base_result.stdout
    assert "src/scope_demo.py:6:" not in base_result.stdout


def test_typ_08_exempts_exact_numeric_and_same_type_checks(tmp_path):
    from scripts.agent_lint import python_rules

    sample = tmp_path / "src/demo.py"
    sample.parent.mkdir(parents=True)
    sample.write_text(
        "def check(value: object, other: object) -> bool:\n"
        "    _ok_int = type(value) is int\n"
        "    _ok_tuple = type(value) not in (int, float)\n"
        "    _ok_same_is = type(value) is not type(other)\n"
        "    _ok_same_eq = type(value) == type(other)\n"
        "    _bad_bool = type(value) is not bool\n"
        "    _bad_bool_tuple = type(value) in (int, bool)\n"
        "    _bad_str = type(value) is str\n"
        "    _bad_eq_int = type(value) == int\n"
        "    _bad_ne_float = type(value) != float\n"
        "    _bad_bytes = type(value) in (str, bytes)\n"
        "    return bool(_ok_int and _ok_tuple and _ok_same_is and _ok_same_eq)\n"
    )
    issues = python_rules.check_files(tmp_path, [Path("src/demo.py")], diff_only=False)
    lines = {int(issue.split(":")[1]) for issue in issues if "G.TYP.08" in issue}
    assert lines == {6, 7, 8, 9, 10, 11}


def test_rules_catch_cls11_nested_fio05_nam01_and_cli_plr6301(tmp_path):
    from scripts.agent_lint import python_rules

    sample = tmp_path / "src/vault_like.py"
    sample.parent.mkdir(parents=True)
    sample.write_text(
        "class Outer:\n"
        "    def _secret(self) -> None:\n"
        "        pass\n\n"
        "    def public(self) -> None:\n"
        "        pass\n\n"
        "    def start(self, url: str, name: str, path: str) -> tuple[str, str, str, str]:\n"
        "        outer = self\n\n"
        "        class _Nested:\n"
        "            def _own(self) -> None:\n"
        "                pass\n\n"
        "            def do_CONNECT(self) -> None:  # noqa: N802\n"
        "                self._own()\n"
        "                outer._secret()\n"
        "                outer.public()\n\n"
        "            def do_SAFE(self) -> None:  # noqa: G.NAM.01\n"
        "                pass\n\n"
        "        _bad_url = url + '/v1'\n"
        "        _bad_rel = 'logs/' + name\n"
        "        _ok_root = '/' + path\n"
        "        _ok_fmt = f'{url}/v1'\n"
        "        return _bad_url, _bad_rel, _ok_root, _ok_fmt\n"
    )
    issues = python_rules.check_files(tmp_path, [Path("src/vault_like.py")], diff_only=False)
    cls11_lines = {int(issue.split(":")[1]) for issue in issues if "G.CLS.11" in issue}
    fio05_lines = {int(issue.split(":")[1]) for issue in issues if "G.FIO.05" in issue}
    nam01_lines = {int(issue.split(":")[1]) for issue in issues if "G.NAM.01" in issue}
    assert cls11_lines == {17}
    assert fio05_lines == {23, 24}
    assert nam01_lines == {15}


def test_python_rules_cli_reports_plr6301_with_changed_lines(project):
    target = project / "src/plr_demo.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "class Worker:\n"
        "    def old_method(self, value: int) -> int:\n"
        "        return value + 1\n"
    )
    subprocess.run([git_executable(), "-C", project, "add", "src/plr_demo.py"], check=True)
    subprocess.run(
        [
            git_executable(),
            "-C",
            project,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "add plr baseline",
        ],
        check=True,
    )
    target.write_text(
        target.read_text()
        + "\n    def new_static_candidate(self, value: int) -> int:\n"
        "        return value * 2\n"
    )
    subprocess.run([git_executable(), "-C", project, "add", "src/plr_demo.py"], check=True)
    subprocess.run(
        [
            git_executable(),
            "-C",
            project,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "add plr violation",
        ],
        check=True,
    )
    shutil.copyfile(ROOT / "scripts/agent_lint/python_rules.py", project / "scripts/agent_lint/python_rules.py")
    stub = _install_stub_pylint(project, f"#!{sys.executable}\nimport sys\nsys.exit(0)\n")
    res = subprocess.run(
        [
            sys.executable,
            str(project / "scripts/agent_lint/python_rules.py"),
            "--changed-lines",
            "--base",
            "HEAD~1",
            "src/plr_demo.py",
        ],
        cwd=project,
        env={**os.environ, "CORSI_PYLINT_BIN": str(stub)},
        capture_output=True,
        text=True,
    )
    assert res.returncode == 1
    assert "src/plr_demo.py:5:9: no-self-use" in res.stdout
    assert "src/plr_demo.py:2:" not in res.stdout


def test_stop_catches_stale_st_selection_on_file_deletion(project):
    shutil.copyfile(ROOT / "scripts/_selection_common.py", project / "scripts/_selection_common.py")
    shutil.copyfile(ROOT / "scripts/select_st.py", project / "scripts/select_st.py")
    removed = project / "src/removed.py"
    removed.parent.mkdir(parents=True)
    removed.write_text("VALUE = 1\n")
    st_file = project / "tests/system_tests/test_smoke.py"
    st_file.parent.mkdir(parents=True)
    st_file.write_text("import pytest\n\n@pytest.mark.replay_e2e\ndef test_smoke(): pass\n")
    (project / "scripts/st_selection.json").write_text(
        json.dumps(
            {
                "version": 1,
                "exempt_prefixes": ["docs/"],
                "exempt_files": ["AGENTS.md"],
                "groups": {
                    "demo": {
                        "sources": ["src/removed.py"],
                        "replay_e2e": ["tests/system_tests/test_smoke.py"],
                        "live_env": [],
                    }
                },
            }
        )
    )
    subprocess.run([git_executable(), "-C", project, "add", "."], check=True)
    subprocess.run(
        [
            git_executable(),
            "-C",
            project,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "add st rules",
        ],
        check=True,
    )
    removed.unlink()
    reply = CODEX.notify(project, CODEX.make_stop(False))
    assert reply["decision"] == CODEX.stop_decision
    assert "src/removed.py" in reply["reason"]


def test_stop_reports_e302_err_13_fnm_03_and_typ_07(project):
    stop = CODEX.make_stop(False)
    target = project / "src/codecheck_sediment.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "class BudgetStop(RuntimeError):\n"
        "    pass\n\n\n"
        "class CustomFail(ValueError):\n"
        "    pass\n\n\n"
        "FAILURES = (CustomFail,)\n\n\n"
        "def first_fn() -> int:\n"
        "    return 1\n\n"
        "def missing_blank_line() -> int:\n"
        "    return 2\n\n\n"
        "def too_many_args(a, b, c, d, e, f, g, h, i, j, k):\n"
        "    return (a, b, c, d, e, f, g, h, i, j, k)\n\n\n"
        "def bad_reraise_before_non_parent():\n"
        "    try:\n"
        "        return first_fn()\n"
        "    except BudgetStop:\n"
        "        raise\n"
        "    except FAILURES:\n"
        "        return 0\n\n\n"
        "def ok_reraise_before_parent():\n"
        "    try:\n"
        "        return first_fn()\n"
        "    except BudgetStop:\n"
        "        raise\n"
        "    except Exception:\n"
        "        return 0\n\n\n"
        "def dict_reads(key: str):\n"
        "    grouped: dict[str, list[str]] = {}\n"
        "    grouped.setdefault(key, []).append(key)\n"
        "    bad = grouped[key]\n"
        "    safe_get = grouped.get(key, [])\n"
        "    safe_in = grouped[key] if key in grouped else []\n"
        "    try:\n"
        "        safe_try = grouped[key]\n"
        "    except KeyError:\n"
        "        safe_try = []\n"
        "    return bad, safe_get, safe_in, safe_try\n"
    )
    reason = CODEX.notify(project, stop)["reason"]
    assert "src/codecheck_sediment.py:15:1: blank-lines-top-level" in reason
    assert "src/codecheck_sediment.py:19: G.FNM.03" in reason
    assert "src/codecheck_sediment.py:26: G.ERR.13" in reason
    assert "src/codecheck_sediment.py:35: G.ERR.13" not in reason
    assert "src/codecheck_sediment.py:44: G.TYP.07" in reason
    assert "src/codecheck_sediment.py:45: G.TYP.07" not in reason
    assert "src/codecheck_sediment.py:48: G.TYP.07" not in reason


def test_example_diagnostics_validates_optional_models_section(project):
    from scripts.agent_lint import check

    examples = project / "examples/demo_model"
    examples.mkdir(parents=True)
    (examples / "README.md").write_text("# Demo Model\n")
    (project / "examples/README.md").write_text("[demo_model](demo_model/README.md#demo-model)\n")
    (examples / "rsi-lab-model.yaml").write_text("title: Demo Model\nrunner: unknown_model_runner\n")

    runner_dst = project / "corsi/lab/tools/rsi_lab_local_model.py"
    runner_dst.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / "corsi/lab/tools/rsi_lab_local_model.py", runner_dst)
    subprocess.run([git_executable(), "-C", project, "add", "examples"], check=True)

    catalog = project / "corsi/application/catalog/catalog.yaml"
    catalog.parent.mkdir(parents=True, exist_ok=True)
    catalog.write_text(json.dumps({"configurations": {}, "artifacts": {}, "models": {}}))
    assert check.example_diagnostics(project) == []

    catalog.write_text(
        json.dumps(
            {
                "configurations": {},
                "artifacts": {},
                "models": {"demo": "examples/demo_model/rsi-lab-model.yaml"},
            }
        )
    )
    issues = check.example_diagnostics(project)
    assert any("models.demo" in issue and "未知 model runner" in issue for issue in issues)

    runner_dst.write_text(
        runner_dst.read_text(encoding="utf-8") + '\nBUILTIN_RUNNERS["demo_runner"] = "rsi_lab_demo.py"\n',
        encoding="utf-8",
    )
    runner_stub = runner_dst.with_name("rsi_lab_demo.py")
    runner_stub.write_text("# stub\n", encoding="utf-8")
    (examples / "rsi-lab-model.yaml").write_text("title: Demo Model\nrunner: demo_runner\n", encoding="utf-8")
    assert check.example_diagnostics(project) == []

    runner_stub.unlink()
    issues = check.example_diagnostics(project)
    assert any("models.demo" in issue and "model runner 模块缺失" in issue for issue in issues)

@pytest.mark.unit
def test_layer_diagnostics_enforces_ten_boundary_rules(tmp_path):
    from scripts.agent_lint import check

    violations = {
        "corsi/contracts/bad.py": "import corsi.substrate.storage\n",
        "corsi/substrate/bad.py": "from corsi.kernel import recipe\n",
        "corsi/kernel/bad_app.py": "import corsi.application.command\n",
        "corsi/kernel/bad_algo.py": 'TARGET = "corsi.algorithm.ahe.orchestrator"\n',
        "corsi/algorithm/bad.py": "import corsi.report.catalog\n",
        "corsi/orchestration/bad_import.py": "from corsi.algorithm.gepa import operators\n",
        "corsi/orchestration/bad_literal.py": 'TARGET = "corsi.algorithm.gepa.operators"\n',
        "corsi/harness/bad.py": "import corsi.application.experiment\n",
        "corsi/adapters/bad.py": "from corsi.application import harness\n",
        "corsi/application/bad_swebench.py": "import corsi.adapters.benchmark.swebench.reference\n",
        "corsi/application/bad_games.py": "from corsi.adapters.target.games import finish\n",
        "corsi/lab/bad.py": "import corsi.cli.main\n",
        "corsi/cli/bad.py": "import corsi.lab.server\n",
        "corsi/cli/bad_mcp.py": "import corsi.mcp.server\n",
        "corsi/lab/bad_mcp.py": "from corsi.mcp import tools\n",
        "corsi/application/bad_mcp.py": "import corsi.mcp.tools\n",
        "corsi/mcp/bad_cli.py": "import corsi.cli.main\n",
        "corsi/mcp/bad_lab.py": "from corsi.lab import server\n",
        "corsi/report/bad_adapter.py": "from corsi.adapters.shared import harness_options\n",
        "corsi/report/bad_app.py": "import corsi.application.resource_transfer\n",
    }
    for rel, content in violations.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    issues = check.layer_diagnostics(tmp_path)
    assert {issue.split(":", 1)[0] for issue in issues} == set(violations)
    for rel in violations:
        assert any(issue.startswith(f"{rel}:1 LAYER_BOUNDARY ") for issue in issues), rel


@pytest.mark.unit
def test_layer_diagnostics_accepts_valid_layer_imports(tmp_path):
    from scripts.agent_lint import check

    valid_files = {
        "corsi/substrate/ok.py": "import corsi.contracts.models\n",
        "corsi/kernel/ok.py": (
            "import corsi.contracts.models\n"
            "import corsi.substrate.execution\n"
            "import corsi.harness.harness_options\n"
        ),
        "corsi/orchestration/ok.py": "import corsi.kernel.runtime\nimport corsi.contracts.registry\n",
        "corsi/algorithm/ok.py": "import corsi.orchestration.registry\nimport corsi.kernel.runtime\n",
        "corsi/application/ok.py": (
            "import corsi.kernel.assembly\n"
            "import corsi.report.catalog\n"
            "import corsi.adapters.benchmark.lifecycle\n"
        ),
        "corsi/cli/ok.py": "import corsi.application.command\nimport corsi.report.progress\n",
        "corsi/mcp/ok.py": "import corsi.application.plan\nimport corsi.report.records\nimport corsi.contracts.acp\n",
        "corsi/lab/ok.py": "import corsi.application.experiment\nimport corsi.report.catalog\n",
        "corsi/report/ok.py": (
            "import corsi.contracts.methods\n"
            "import corsi.substrate.storage.snapshot_store\n"
            "import corsi.kernel.state.run\n"
        ),
    }
    for rel, content in valid_files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    assert check.layer_diagnostics(tmp_path) == []


@pytest.mark.unit
def test_layer_allowlist_is_empty():
    from scripts.agent_lint import check

    assert check.LAYER_ALLOWLIST == set()


def test_missing_pylint_reports_explicitly_for_cli_without_blocking_stop_hook(project):
    test_only = project / "tests/test_only.py"
    test_only.parent.mkdir(parents=True)
    test_only.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    assert CODEX.notify(project, CODEX.make_stop(False), env={"CORSI_PYLINT_BIN": ""}) == {}

    prod = project / "src/prod_mod.py"
    prod.parent.mkdir(parents=True)
    prod.write_text("VALUE = 1\n", encoding="utf-8")
    assert CODEX.notify(project, CODEX.make_stop(False), env={"CORSI_PYLINT_BIN": ""}) == {}

    prod.write_text("VALUE = (item := 1)\n", encoding="utf-8")
    reply = CODEX.notify(project, CODEX.make_stop(False), env={"CORSI_PYLINT_BIN": ""})
    assert "G.OPR.04" in reply["reason"]
    assert "PYLINT_MISSING" not in reply["reason"]

    cli_result = subprocess.run(
        [sys.executable, project / "scripts/agent_lint/python_rules.py", "--base", "HEAD"],
        cwd=project,
        env={**os.environ, "CORSI_PYLINT_BIN": ""},
        capture_output=True,
        text=True,
    )
    assert cli_result.returncode == 1
    assert "PYLINT_MISSING" in cli_result.stdout
    assert "uv sync --group codecheck" in cli_result.stdout


def test_pylint_whitelist_semantic_layer_and_diff_filtering(project):
    mod = project / "src/sem.py"
    mod.parent.mkdir(parents=True)
    mod.write_text(
        "def old_fn(items=None):\n"
        "    return items\n",
        encoding="utf-8",
    )
    subprocess.run([git_executable(), "-C", project, "add", "src/sem.py"], check=True)
    subprocess.run(
        [
            git_executable(),
            "-C",
            project,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "sem baseline",
        ],
        check=True,
    )
    argv_log = project / ".git/pylint-argv.json"
    stub = _install_stub_pylint(
        project,
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        f"Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]))\n"
        "print('src/sem.py:1:11: W0102 (dangerous-default-value): Dangerous default value []')\n"
        "print('src/sem.py:8:11: W0102 (dangerous-default-value): Dangerous default value {}')\n"
        "print('src/sem.py:9:4: W0621 (redefined-outer-name): suppressed line')\n"
        "print('src/sem.py:10:0: C0103 (invalid-name): unmapped diagnostic should be ignored')\n"
        "sys.exit(4)\n",
    )
    mod.write_text(
        mod.read_text(encoding="utf-8")
        + "\n\nOUTER = 1\n\n\n"
        "def new_fn(cache=None):\n"
        "    OUTER = 2  # noqa: G.VAR.03\n"
        "    return (cache, OUTER)\n",
        encoding="utf-8",
    )
    subprocess.run([git_executable(), "-C", project, "add", "src/sem.py"], check=True)
    subprocess.run(
        [
            git_executable(),
            "-C",
            project,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "sem change",
        ],
        check=True,
    )
    res = subprocess.run(
        [sys.executable, project / "scripts/agent_lint/python_rules.py", "--base", "HEAD~1"],
        cwd=project,
        env={**os.environ, "CORSI_PYLINT_BIN": str(stub)},
        capture_output=True,
        text=True,
    )
    assert res.returncode == 1
    assert "src/sem.py:8: G.FNM.01 [W0102/dangerous-default-value]" in res.stdout
    assert "src/sem.py:1:" not in res.stdout
    assert "src/sem.py:9:" not in res.stdout
    assert "C0103" not in res.stdout
    recorded = json.loads(argv_log.read_text(encoding="utf-8"))
    assert "--disable=all" in recorded
    assert "--score=n" in recorded
    assert "--persistent=n" in recorded
    assert "--reports=n" in recorded
    assert any(arg.startswith("--enable=") and "dangerous-default-value" in arg for arg in recorded)
    assert recorded[-1] == "src/sem.py"


def test_cli_auto_discovers_changed_files_and_forwards_base_for_plr6301(project):
    target = project / "src/worker_cls.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "class Worker:\n"
        "    def legacy_method(self, value: int) -> int:\n"
        "        return value + 1\n",
        encoding="utf-8",
    )
    subprocess.run([git_executable(), "-C", project, "add", "src/worker_cls.py"], check=True)
    subprocess.run(
        [
            git_executable(),
            "-C",
            project,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "legacy worker",
        ],
        check=True,
    )
    target.write_text(
        target.read_text(encoding="utf-8")
        + "\n    def added_method(self, value: int) -> int:\n"
        "        return value * 2\n",
        encoding="utf-8",
    )
    subprocess.run([git_executable(), "-C", project, "add", "src/worker_cls.py"], check=True)
    subprocess.run(
        [
            git_executable(),
            "-C",
            project,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "added method",
        ],
        check=True,
    )
    res = subprocess.run(
        [sys.executable, project / "scripts/agent_lint/python_rules.py", "--base", "HEAD~1"],
        cwd=project,
        env={**os.environ, "CORSI_PYLINT_BIN": str(project / ".git/stub-pylint")},
        capture_output=True,
        text=True,
    )
    assert res.returncode == 1
    assert "src/worker_cls.py:5:9: no-self-use" in res.stdout
    assert "src/worker_cls.py:2:" not in res.stdout


def test_architecture_lint_blocks_layer_violations_and_orphans(project):
    bad_src = project / "corsi/application/bad.py"
    bad_src.parent.mkdir(parents=True)
    bad_src.write_text("from corsi.cli import main\nimport examples.demo\n", encoding="utf-8")

    algo = project / "corsi/algorithm/demo"
    algo.mkdir(parents=True)
    (algo / "__init__.py").write_text("", encoding="utf-8")
    (algo / "orchestrator.py").write_text("import tests.helper\n", encoding="utf-8")
    (algo / "orphan.py").write_text("VALUE = 1\n", encoding="utf-8")
    (algo / "recipe.yaml").write_text(
        "scope_limit:\n  editable: [prompt]\n  readonly: []\nfilter:\n  module: examples.demo.filter\n",
        encoding="utf-8",
    )

    bad = subprocess.run(
        [sys.executable, project / "scripts/agent_lint/check.py", "--arch-only"],
        cwd=project,
        capture_output=True,
        text=True,
    )
    assert bad.returncode == 1
    for expected in (
        "LAYER_BOUNDARY application 层禁止反向引用 corsi.cli",
        "LAYER_BOUNDARY corsi 层禁止反向引用 examples.demo",
        "LAYER_BOUNDARY corsi 层禁止反向引用 tests.helper",
        "ALGORITHM_LAYER_BOUNDARY",
        "corsi/algorithm/demo/orphan.py ALGORITHM_ORPHAN",
    ):
        assert expected in bad.stdout

    bad_src.write_text("VALUE = 1\n", encoding="utf-8")
    (algo / "orchestrator.py").write_text("from corsi.algorithm.demo import orphan\n_ = orphan.VALUE\n")
    (algo / "recipe.yaml").write_text(
        "scope_limit:\n  editable: [prompt]\n  readonly: []\n",
        encoding="utf-8",
    )
    clean = subprocess.run(
        [sys.executable, project / "scripts/agent_lint/check.py", "--arch-only"],
        cwd=project,
        capture_output=True,
        text=True,
    )
    assert clean.returncode == 0, clean.stdout + clean.stderr


def test_algorithm_orphan_matches_symbol_suffix_with_dot_boundary(project):
    from scripts.agent_lint import check

    algo = project / "corsi/algorithm/demo"
    algo.mkdir(parents=True)
    (algo / "__init__.py").write_text("", encoding="utf-8")
    (algo / "helper.py").write_text("class DemoHelper:\n    pass\n", encoding="utf-8")
    (algo / "recipe.yaml").write_text(
        "scope_limit:\n  editable: [prompt]\n  readonly: []\n"
        "helper: corsi.algorithm.demo.helper_extra.Foo\n",
        encoding="utf-8",
    )
    issues = check.algorithm_orphan_diagnostics(project)
    assert issues == ["corsi/algorithm/demo/helper.py ALGORITHM_ORPHAN 算法模块未被任何入口、编排器或注册路径引用"]

    (algo / "recipe.yaml").write_text(
        "scope_limit:\n  editable: [prompt]\n  readonly: []\n"
        "helper: corsi.algorithm.demo.helper.DemoHelper\n",
        encoding="utf-8",
    )
    assert check.algorithm_orphan_diagnostics(project) == []


def test_pylint_diagnostics_surfaces_syntax_and_fatal_errors(project):
    sys.path.insert(0, str(project / "scripts/agent_lint"))
    try:
        import python_rules
    finally:
        sys.path.pop(0)

    mod = project / "src/mod_err.py"
    mod.parent.mkdir(parents=True)
    mod.write_text("VALUE = 1  # noqa: G.VAR.02\n", encoding="utf-8")
    rel = Path("src/mod_err.py")

    def _run_stub(script_body: str) -> list[str]:
        stub = _install_stub_pylint(project, f"#!{sys.executable}\n{script_body}")
        return python_rules.pylint_diagnostics(project, str(stub), [rel], diff_only=False)

    syntax_only = _run_stub(
        "import sys\n"
        "print('src/mod_err.py:1:0: E0001 (syntax-error): Parsing failed')\n"
        "sys.exit(2)\n"
    )
    assert any("PYLINT_ERROR" in issue and "E0001" in issue for issue in syntax_only)

    mixed_syntax_and_warn = _run_stub(
        "import sys\n"
        "print('src/mod_err.py:1:11: W0102 (dangerous-default-value): Dangerous default value []')\n"
        "print('src/mod_err.py:2:0: E0001 (syntax-error): Parsing failed')\n"
        "sys.exit(6)\n"
    )
    assert any("G.FNM.01 [W0102/dangerous-default-value]" in issue for issue in mixed_syntax_and_warn)
    assert any("PYLINT_ERROR" in issue for issue in mixed_syntax_and_warn)

    fatal_with_warn = _run_stub(
        "import sys\n"
        "print('src/mod_err.py:1:11: W0102 (dangerous-default-value): Dangerous default value []')\n"
        "print('fatal failure', file=sys.stderr)\n"
        "sys.exit(5)\n"
    )
    assert any("G.FNM.01 [W0102/dangerous-default-value]" in issue for issue in fatal_with_warn)
    assert any("PYLINT_ERROR" in issue and "fatal failure" in issue for issue in fatal_with_warn)

    suppressed_mapped_err = _run_stub(
        "import sys\n"
        "print('src/mod_err.py:1:0: E0102 (function-redefined): function already defined')\n"
        "sys.exit(2)\n"
    )
    assert suppressed_mapped_err == []


def test_python_rules_diverged_base_uses_merge_base(project):
    git_bin = git_executable()

    def _git(*args: str, cwd: Path = project) -> str:
        return subprocess.run(
            [
                git_bin,
                "-C",
                str(cwd),
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.org",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    _git("branch", "feature")
    other = project / "src/other_branch.py"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text("bad = (x := 1)\n", encoding="utf-8")
    _git("add", "src/other_branch.py")
    _git("commit", "-qm", "upstream advance")
    _git("branch", "upstream_dev")

    _git("checkout", "-q", "feature")
    feat = project / "src/feature_mod.py"
    feat.parent.mkdir(parents=True, exist_ok=True)
    feat.write_text("VALUE = 1\n", encoding="utf-8")
    _git("add", "src/feature_mod.py")
    _git("commit", "-qm", "feature change")

    clean = subprocess.run(
        [sys.executable, project / "scripts/agent_lint/python_rules.py", "--base", "upstream_dev"],
        cwd=project,
        env={**os.environ, "CORSI_PYLINT_BIN": str(project / ".git/stub-pylint")},
        capture_output=True,
        text=True,
    )
    assert clean.returncode == 0, clean.stdout + clean.stderr
    assert "other_branch.py" not in clean.stdout

    feat.write_text("VALUE = 1\nbad = (y := 2)\n", encoding="utf-8")
    dirty = subprocess.run(
        [sys.executable, project / "scripts/agent_lint/python_rules.py", "--base", "upstream_dev"],
        cwd=project,
        env={**os.environ, "CORSI_PYLINT_BIN": str(project / ".git/stub-pylint")},
        capture_output=True,
        text=True,
    )
    assert dirty.returncode == 1
    assert "src/feature_mod.py:2: G.OPR.04" in dirty.stdout
    assert "other_branch.py" not in dirty.stdout


def test_algorithm_orphan_scans_subpackages_and_runnable_examples(project):
    from scripts.agent_lint import check

    algo_op_dir = project / "corsi/algorithm/demo/operators/optimize"
    algo_op_dir.mkdir(parents=True)
    (project / "corsi/algorithm/demo/__init__.py").write_text("", encoding="utf-8")
    (algo_op_dir / "unused_op.py").write_text("class UnusedOp:\n    pass\n", encoding="utf-8")
    expected = (
        "corsi/algorithm/demo/operators/optimize/unused_op.py "
        "ALGORITHM_ORPHAN 算法模块未被任何入口、编排器或注册路径引用"
    )
    assert check.algorithm_orphan_diagnostics(project) == [expected]

    test_dir = project / "tests/unit_tests"
    test_dir.mkdir(parents=True, exist_ok=True)
    (test_dir / "test_demo.py").write_text(
        "from corsi.algorithm.demo.operators.optimize.unused_op import UnusedOp\n",
        encoding="utf-8",
    )
    ex_dir = project / "examples/demo"
    ex_dir.mkdir(parents=True)
    (ex_dir / "demo.example.yaml").write_text(
        "module: corsi.algorithm.demo.operators.optimize.unused_op.UnusedOp\n",
        encoding="utf-8",
    )
    assert check.algorithm_orphan_diagnostics(project) == [expected]

    (ex_dir / "run.yaml").write_text(
        "module: corsi.algorithm.demo.operators.optimize.unused_op.UnusedOp\n",
        encoding="utf-8",
    )
    assert check.algorithm_orphan_diagnostics(project) == []


def test_codecheck_rules_catch_ser03_psl03_nam04_and_fmt07_compat(tmp_path):
    from scripts.agent_lint import python_rules

    bad_ser = tmp_path / "pkg/bad_ser.py"
    bad_ser.parent.mkdir(parents=True, exist_ok=True)
    bad_ser.write_text(
        "import yaml\n"
        "from yaml import load as yload\n"
        "\n"
        "def f(text):\n"
        "    a = yaml.load(text, Loader=yaml.SafeLoader)\n"
        "    b = yload(text, Loader=yaml.SafeLoader)\n"
        "    c = yaml.safe_load(text)\n"
        "    loader = yaml.SafeLoader(text)\n"
        "    d = loader.get_single_data()\n"
        "    return a, b, c, d\n",
        encoding="utf-8",
    )
    ser_issues = python_rules.check_file(tmp_path, Path("pkg/bad_ser.py"))
    assert [i for i in ser_issues if "G.SER.03" in i] == [
        "pkg/bad_ser.py:5: G.SER.03 禁止使用 yaml.load()，请改用 yaml.safe_load() 或 SafeLoader.get_single_data()",
        "pkg/bad_ser.py:6: G.SER.03 禁止使用 yaml.load()，请改用 yaml.safe_load() 或 SafeLoader.get_single_data()",
    ]

    bad_psl = tmp_path / "pkg/bad_psl.py"
    bad_psl.write_text(
        "import sys\n"
        "sys.path.insert(0, '/x')\n"
        "sys.path.insert(1, '/y')\n"
        "sys.path.append('/z')\n",
        encoding="utf-8",
    )
    psl_issues = python_rules.check_file(tmp_path, Path("pkg/bad_psl.py"))
    assert [i for i in psl_issues if "G.PSL.03" in i] == [
        "pkg/bad_psl.py:2: G.PSL.03 修改 sys.path 时避免使用 insert(0, ...) "
        "以防模块重名覆盖，请改用 sys.path.append() 或标准包导入"
    ]

    bad_nam = tmp_path / "pkg/bad_nam.py"
    bad_nam.write_text(
        "class H:\n"
        "    def log_message(self, format, *args):  # noqa: A002\n"
        "        return format, args\n"
        "\n"
        "    def ok_message(self, fmt, *args):\n"
        "        return fmt, args\n",
        encoding="utf-8",
    )
    nam_issues = python_rules.check_file(tmp_path, Path("pkg/bad_nam.py"))
    assert len([i for i in nam_issues if "G.NAM.04" in i]) == 1
    assert "pkg/bad_nam.py:2: G.NAM.04 参数名 'format' 重用了内置名" in nam_issues[0]

    bad_fmt_from = tmp_path / "pkg/bad_fmt_from.py"
    bad_fmt_from.write_text("import tomllib\nfrom pathlib import Path\n", encoding="utf-8")
    fmt_from_issues = python_rules.check_file(tmp_path, Path("pkg/bad_fmt_from.py"))
    assert len([i for i in fmt_from_issues if "G.FMT.07" in i]) == 1
    assert "pkg/bad_fmt_from.py:2: G.FMT.07 标准库导入 'pathlib' 不应位于 'tomllib' 之后" in fmt_from_issues[0]

    bad_fmt_imp = tmp_path / "pkg/bad_fmt_imp.py"
    bad_fmt_imp.write_text("import tomllib\nimport urllib\n", encoding="utf-8")
    fmt_imp_issues = python_rules.check_file(tmp_path, Path("pkg/bad_fmt_imp.py"))
    assert len([i for i in fmt_imp_issues if "G.FMT.07" in i]) == 1
    assert "pkg/bad_fmt_imp.py:2: G.FMT.07 标准库导入 'urllib' 不应位于 'tomllib' 之后" in fmt_imp_issues[0]

    good_fmt = tmp_path / "pkg/good_fmt.py"
    good_fmt.write_text("from pathlib import Path\n\nfrom tomllib import loads as load_toml\n", encoding="utf-8")
    assert python_rules.check_file(tmp_path, Path("pkg/good_fmt.py")) == []


def test_stop_hook_runs_js_rules_and_frontend_hints(project, tmp_path):
    shutil.copyfile(ROOT / "scripts/select_fe.py", project / "scripts/select_fe.py")
    shutil.copyfile(ROOT / "scripts/_selection_common.py", project / "scripts/_selection_common.py")
    static_dir = project / "corsi/lab/static"
    static_dir.mkdir(parents=True, exist_ok=True)
    fe_test = project / "tests/plugins/rsi_lab/rsi_lab_frontend.cjs"
    fe_test.parent.mkdir(parents=True, exist_ok=True)
    fe_test.write_text("", encoding="utf-8")
    (project / "scripts/fe_selection.json").write_text(
        json.dumps(
            {
                "version": 1,
                "groups": {
                    "rsi-lab-frontend": {
                        "tier": "unit",
                        "sources": ["corsi/lab/static/", "tests/plugins/rsi_lab/rsi_lab_frontend.cjs"],
                        "tests": ["tests/plugins/rsi_lab/rsi_lab_frontend.cjs"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    stub_node = tmp_path / "stub_node.py"
    stub_node.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(0)\n", encoding="utf-8")
    stub_node.chmod(0o755)
    subprocess.run([git_executable(), "-C", project, "add", "."], check=True)
    subprocess.run(
        [
            git_executable(),
            "-C",
            project,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "add fe selection fixture",
        ],
        check=True,
    )

    (static_dir / "widget.js").write_text("var bad = 1;\n", encoding="utf-8")
    reply = CODEX.notify(project, CODEX.make_stop(False), env={"CORSI_NODE_BIN": str(stub_node)})
    assert reply["decision"] == "block"
    assert "JS.CODE.3.1" in reply["reason"]
    assert "make test" in reply["reason"]

    (project / "scripts/fe_selection.json").write_text('{"version": 99}', encoding="utf-8")
    bad_rules_reply = CLAUDE.notify(project, CLAUDE.make_stop(False), env={"CORSI_NODE_BIN": str(stub_node)})
    assert bad_rules_reply["decision"] == "block"
    assert "FE rule validation failed" in bad_rules_reply["reason"] or "前端选例规则校验失败" in bad_rules_reply["reason"]


def test_feedback_resolve_root_uses_worktree_cwd(tmp_path):
    from scripts.agent_lint import feedback

    default_root = tmp_path / "main"
    worktree = tmp_path / "wt"
    (default_root / "scripts/agent_lint").mkdir(parents=True)
    (default_root / "scripts/agent_lint/check.py").write_text("", encoding="utf-8")
    (worktree / "scripts/agent_lint").mkdir(parents=True)
    (worktree / "scripts/agent_lint/check.py").write_text("", encoding="utf-8")
    subprocess.run([git_executable(), "init", "-q", str(worktree)], check=True)
    assert feedback._resolve_root({"cwd": str(worktree)}, default_root) == worktree.resolve()
    assert feedback._resolve_root({}, default_root) == default_root


def test_new_codecheck_rules_cover_gap_batch(tmp_path):
    from scripts.agent_lint import python_rules

    sample = tmp_path / "pkg/gaps.py"
    sample.parent.mkdir(parents=True, exist_ok=True)
    long_ignore = "x = 1  # " + ("a" * 105) + "  # type: ignore[assignment]\n"
    sample.write_text(
        "import asyncio\n"
        "import json\n"
        "import os\n"
        "import sys\n"
        + "def inline(): ...\n"
        + long_ignore
        + "class Worker:\n"
        "    def __init__(self):\n"
        "        self.BadAttr = 1\n"
        "    def recover(self, item):\n"
        '        """Stub."""\n'
        "        del item\n"
        "def run(path, obj):\n"
        "    os.open(path, os.O_CREAT | os.O_WRONLY)\n"
        "    _ = obj._priv  # noqa: SLF001\n"
        "    fn = lambda x: x  # noqa: E731\n"
        "    import json\n"
        "    try:\n"
        "        json.loads('{}')\n"
        "    except (json.JSONDecodeError, Exception):\n"
        "        pass\n"
        "    try:\n"
        "        json.loads('{}')\n"
        "    except asyncio.CancelledError:\n"
        "        raise\n"
        "    except BaseException:\n"
        "        pass\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )
    issues = python_rules.check_file(tmp_path, Path("pkg/gaps.py"))
    codes = {rule for rule in ("G.FMT.08", "G.FMT.02", "G.NAM.01", "G.CLS.07", "G.FIO.01", "G.VAR.03", "G.ERR.09", "G.ERR.11") if any(rule in i for i in issues)}
    assert {"G.FMT.08", "G.FMT.02", "G.NAM.01", "G.CLS.07", "G.FIO.01", "G.VAR.03", "G.ERR.09", "G.ERR.11"}.issubset(codes)
    assert any("SLF001" in i for i in issues)
    assert any("E731" in i for i in issues)
    assert not any("G.ERR.13" in i for i in issues)


def test_test_lint_rules_and_exemptions(tmp_path):
    from scripts.agent_lint import test_rules

    bad = tmp_path / "tests/unit_tests/test_sample.py"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text(
        "import itertools\n"
        "import pytest\n\n"
        "def test_loop_raises():\n"
        "    for x in (1, 2):\n"
        "        with pytest.raises(ValueError):\n"
        "            int(x)\n\n"
        "@pytest.mark.parametrize('a', [1, 2])\n"
        "@pytest.mark.parametrize('b', [3, 4])\n"
        "def test_stacked(a, b):\n"
        "    assert a < b\n\n"
        "@pytest.mark.parametrize('p', list(itertools.product([1, 2], [3, 4])))\n"
        "def test_product(p):\n"
        "    assert p\n\n"
        "@pytest.mark.parametrize('v', [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19])\n"
        "def test_boundary_table(v):\n"
        "    assert v >= 0\n\n"
        "@pytest.mark.parametrize('v', [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20])\n"
        "def test_large(v):\n"
        "    assert v >= 0\n\n"
        "def test_exempt_loop():\n"
        "    for x in (1, 2):  # test-lint: allow-loop\n"
        "        with pytest.raises(ValueError):\n"
        "            int(x)\n\n"
        "@pytest.mark.parametrize('a', [1, 2])  # test-lint: allow-cartesian\n"
        "@pytest.mark.parametrize('b', [3, 4])\n"
        "def test_exempt_cartesian(a, b):\n"
        "    assert a < b\n\n"
        "@pytest.mark.parametrize('v', [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20])"
        "  # test-lint: allow-large-table\n"
        "def test_exempt_large(v):\n"
        "    assert v >= 0\n",
        encoding="utf-8",
    )
    issues = test_rules.check_test_file(tmp_path, Path("tests/unit_tests/test_sample.py"))
    assert len([i for i in issues if "T.PRM.01" in i]) == 1
    assert len([i for i in issues if "T.PRM.02" in i]) == 2
    assert len([i for i in issues if "T.PRM.03" in i]) == 1


def test_python_rules_excludes_examples_and_aligns_tomllib_with_ruff(tmp_path):
    from scripts.agent_lint import python_rules

    example_file = tmp_path / "examples/demo/replay.py"
    example_file.parent.mkdir(parents=True)
    example_file.write_text(
        "def f(): return 1\n"
        "\n"
        "def g(row, sha):\n"
        "    tasks = {}\n"
        '    return tasks[row["id"]], "target-outputs/" + sha\n',
        encoding="utf-8",
    )
    rel_example = Path("examples/demo/replay.py")
    assert python_rules.check_file(tmp_path, rel_example) == []
    assert python_rules.run_all_checks(tmp_path, [rel_example], diff_only=False, include_pylint=False) == []

    pyproject_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    ruff_start = pyproject_text.index("[tool.ruff]")
    ruff_end = pyproject_text.index("[tool.uv]")
    (tmp_path / "pyproject.toml").write_text(pyproject_text[ruff_start:ruff_end], encoding="utf-8")

    pkg_file = tmp_path / "pkg/rule.py"
    pkg_file.parent.mkdir(parents=True)
    pkg_file.write_text(
        "from pathlib import Path\n"
        "from xml.etree import ElementTree\n"
        "\n"
        "from tomllib import loads as load_toml\n"
        "\n"
        "USED = (Path, ElementTree, load_toml)\n",
        encoding="utf-8",
    )
    rel_pkg = Path("pkg/rule.py")
    ruff = python_rules.find_ruff()
    assert ruff is not None
    assert python_rules.check_file(tmp_path, rel_pkg) == []
    assert python_rules.ruff_diagnostics(tmp_path, ruff, [rel_pkg]) == []

