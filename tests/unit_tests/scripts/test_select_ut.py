# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import json
import logging
import os
import subprocess

import pytest

from scripts import select_ut as selection


def write(root, path, content=""):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


@pytest.fixture
def rules():
    return {"base": [], "groups": {}}


def test_all_relationships_accumulate_and_missing_file_is_reported(tmp_path, rules):
    source = "corsi/sample/source.py"
    mirror = selection.UT + "sample/test_source.py"
    direct = selection.UT + "test_direct.py"
    indirect = selection.UT + "test_indirect.py"
    helper_test = selection.UT + "test_with_helper.py"
    group_dir = selection.UT + "dynamic/"
    grouped = group_dir + "test_dynamic.py"
    missing = "corsi/unconnected.py"
    files = {
        source: "",
        mirror: "",
        direct: "from corsi.sample import source as subject",
        indirect: "from tests.support import helper as shared",
        "tests/support/helper.py": "import corsi.sample.bridge as bridge",
        helper_test: "from tests.support import subject_helper as helper",
        "tests/support/subject_helper.py": "from corsi.sample import source",
        "corsi/sample/bridge.py": "from . import source as implementation",
        selection.UT + "test_relative.py": "from corsi.sample.bridge import value as other",
        grouped: "",
        missing: "",
    }
    for path, content in files.items():
        write(tmp_path, path, content)
    rules["base"] = [grouped + "::test_node"]
    rules["groups"] = {
        "dynamic": {"sources": [source], "tests": [group_dir]},
        "secondary": {"sources": ["corsi/sample/"], "tests": [grouped, mirror]},
    }
    selected = selection.select(tmp_path, files.keys(), [("M", source)], rules)
    assert selected.targets == sorted([mirror, direct, selection.UT + "test_relative.py", group_dir, helper_test])
    assert selected.reasons[mirror] == {f"{source}: mirror", f"{source}: group secondary"}
    assert selected.reasons[direct] == {f"{source}: direct import"}
    assert selected.reasons[selection.UT + "test_relative.py"] == {
        f"{source}: two-hop import via corsi/sample/bridge.py"
    }
    assert selected.reasons[helper_test] == {f"{source}: two-hop import via tests/support/subject_helper.py"}
    assert indirect not in selected.reasons  # Three hops.
    assert selected.reasons[grouped] == {f"{source}: group secondary"}
    assert selected.reasons[rules["base"][0]] == {"base"}
    changed_test = selection.select(tmp_path, files.keys(), [("M", grouped)], rules)
    assert changed_test.reasons[mirror] == {f"{grouped}: group secondary"}
    assert changed_test.reasons[group_dir] == {f"{grouped}: group dynamic"}
    mixed = selection.select(tmp_path, files.keys(), [("M", source), ("M", missing)], rules)
    assert mixed.targets == selected.targets
    assert mixed.unmatched == [missing]
    assert not mixed.fallback


def test_classification(tmp_path, rules):
    cases = [
        ([("M", "docs/testing.md"), ("A", ".agents/skills/tool/run.py")], [selection.DOCUMENT_UT]),
        ([("T", "docs/testing.md")], [selection.UT]),
        ([("M", "corsi/harness/codex/seed/prompts/system.md")], []),
        ([("M", "tests/conftest.py")], [selection.UT]),
        ([("M", selection.SELECTOR)], [selection.UT]),
        ([("M", selection.COMMON_SELECTOR)], [selection.UT]),
        ([("D", selection.UT + "test_deleted.py")], []),
        ([("D", selection.ST + "test_old.py"), ("A", selection.ST + "test_new.py")], []),
        (None, [selection.UT]),
    ]
    for changes, targets in cases:
        paths = {path for status, path in changes or [] if status != "D"}
        assert selection.select(tmp_path, paths, changes, rules).targets == targets


def test_bad_python_analysis_forces_full_even_with_a_mirror(tmp_path, rules):
    source = "corsi/sample.py"
    test = selection.UT + "test_sample.py"
    write(tmp_path, source, "from . import")
    write(tmp_path, test)
    plan = selection.select(tmp_path, {source, test}, [("M", source)], rules)
    assert plan.candidate == [test]
    assert plan.targets == [selection.UT]
    assert plan.fallback[0].startswith(f"{source}: import analysis failed")


def test_st_change_keeps_targeted_ut_and_records_local_st(tmp_path, rules):
    source = "corsi/sample.py"
    test = selection.UT + "test_sample.py"
    st = selection.ST + "test_sample.py"
    for path in (source, test, st):
        write(tmp_path, path)
    paths = {source, test, st}
    changes = [("M", source)]
    plan = selection.select(tmp_path, paths, [*changes, ("A", st)], rules)
    assert plan.candidate == [test]
    assert plan.system == {st}
    assert plan.targets == [test]
    plan = selection.select(tmp_path, paths, changes, rules)
    assert plan.targets == [test]


def test_git_diff_uses_nul_paths_and_both_rename_sides(tmp_path):
    def git(*args):
        return selection.git(tmp_path, *args)

    git("init", "-q")
    git("config", "user.email", "tests@example.invalid")
    git("config", "user.name", "selection test")
    write(tmp_path, "old file.py", "value = 1\n")
    write(tmp_path, "edit.py", "value = 2\n")
    git("add", ".")
    git("commit", "-qm", "base")
    base = selection.resolve(tmp_path, "HEAD")
    # Windows disallows control characters in filenames; the parser still needs
    # to preserve newline names reported by Git on platforms that support them.
    renamed = "new file.py" if os.name == "nt" else "new\nfile.py"
    assert selection.names(b"old file.py\0new\nfile.py\0") == ["old file.py", "new\nfile.py"]
    git("mv", "old file.py", renamed)
    write(tmp_path, "edit.py", "value = 3\n")
    write(tmp_path, "untracked.py")
    assert set(selection.changes_for(tmp_path, None, None)) == {
        ("D", "old file.py"),
        ("A", renamed),
        ("M", "edit.py"),
        ("A", "untracked.py"),
    }
    git("add", ".")
    git("commit", "-qm", "head")
    head = selection.resolve(tmp_path, "HEAD")
    assert set(selection.changes_for(tmp_path, base, head)) == {
        ("D", "old file.py"),
        ("A", renamed),
        ("M", "edit.py"),
        ("A", "untracked.py"),
    }
    assert selection.changes_for(tmp_path, "unavailable", head) is None


def test_st_type_change_runs_only_base_in_ci_and_includes_st_locally(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=selection.PLAN_LOG.name)

    def git(*args):
        return selection.git(tmp_path, *args)

    git("init", "-q")
    git("config", "user.email", "tests@example.invalid")
    git("config", "user.name", "selection test")
    st = selection.ST + "test_changed.py"
    ut = selection.UT + "test_smoke.py"
    ut_node = ut + "::test_runs"
    test_body = "from pathlib import Path\ndef test_runs(): Path(__file__).with_suffix('.ran').touch()\n"
    write(tmp_path, ut, test_body)
    write(tmp_path, ".gitignore", "__pycache__/\n")
    write(tmp_path, "fixture.txt", "link target")
    write(tmp_path, selection.RULES, json.dumps({"base": [ut_node], "groups": {}}))
    (tmp_path / selection.ST).mkdir(parents=True)
    try:
        (tmp_path / st).symlink_to("../../fixture.txt")
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            pytest.skip("Windows account has no symbolic-link privilege")
        raise
    git("add", ".")
    git("commit", "-qm", "symlink")
    base = selection.resolve(tmp_path, "HEAD")

    (tmp_path / st).unlink()
    write(tmp_path, st, test_body)
    assert selection.changes_for(tmp_path, None, None) == [("T", st)]
    git("add", ".")
    git("commit", "-qm", "regular ST")
    head = selection.resolve(tmp_path, "HEAD")

    monkeypatch.setattr(selection, "ROOT", tmp_path)
    assert selection.main(["--ci-run", "--base", base, "--head", head]) == 0
    assert (tmp_path / ut).with_suffix(".ran").exists()
    assert f"Execution targets: {[ut_node]!r}" in caplog.text
    assert not (tmp_path / st).with_suffix(".ran").exists()
    (tmp_path / ut).with_suffix(".ran").unlink()
    assert selection.main(["--run", "--base", base, "--head", head]) == 0
    assert f"Execution targets: {[st, ut_node]!r}" in caplog.text
    assert (tmp_path / ut).with_suffix(".ran").is_file()
    assert (tmp_path / st).with_suffix(".ran").is_file()


def test_historical_replay_reads_head_files_and_current_rules(tmp_path, rules):
    def git(*args):
        return selection.git(tmp_path, *args)

    git("init", "-q")
    git("config", "user.email", "tests@example.invalid")
    git("config", "user.name", "selection test")
    source = "corsi/sample.py"
    test = selection.UT + "test_sample.py"
    write(tmp_path, source, "before = True")
    write(tmp_path, test, "def test_sample(): pass")
    git("add", ".")
    git("commit", "-qm", "base")
    base = selection.resolve(tmp_path, "HEAD")
    write(tmp_path, source, "after = True")
    git("add", ".")
    git("commit", "-qm", "historical head")
    head = selection.resolve(tmp_path, "HEAD")
    (tmp_path / test).unlink()
    write(tmp_path, selection.RULES, json.dumps(rules))
    changes = selection.changes_for(tmp_path, base, head)
    ordinary = selection.head_preview(tmp_path, head, changes, replay=False)
    assert selection.RULES in ordinary.rule_error
    replay = selection.head_preview(tmp_path, head, changes, replay=True)
    assert replay.targets == [test]
    assert replay.reasons[test] == {f"{source}: mirror"}


@pytest.mark.parametrize(
    ("replacement", "message"),
    [
        ('["../escape"]', "invalid repository path"),
        ('["corsi/typo/"]', "no matching file"),
        ('["corsi/", "corsi/"]', "duplicate entry"),
    ],
)
def test_light_validation_reports_field_and_path(tmp_path, rules, replacement, message):
    rules["groups"]["sample"] = {"sources": json.loads(replacement), "tests": []}
    write(tmp_path, selection.RULES, json.dumps(rules))
    with pytest.raises(selection.RuleError, match=rf"groups\.sample\.sources: .*{message}"):
        selection.load_rules(tmp_path, {"corsi/sample.py"})


def test_duplicate_group_names_fail(tmp_path):
    write(tmp_path, selection.RULES, '{"groups":{"same":{},"same":{}},"base":[]}')
    with pytest.raises(selection.RuleError, match="duplicate field or group name 'same'"):
        selection.load_rules(tmp_path, set())


def test_collection_and_real_execution_deduplicate(tmp_path):
    write(tmp_path, "pytest.ini", "[pytest]\n")
    folder = selection.UT + "demo/"
    path = folder + "test_example.py"
    node = path + "::test_run[old]"
    write(
        tmp_path,
        path,
        "import pytest\n@pytest.mark.parametrize('value', ['old'])\ndef test_run(value):\n    print('BODY-EXECUTED')\n",
    )
    targets = {folder, path, node}
    selection.check_collection(tmp_path, targets)
    launch = subprocess.run(
        [selection.sys.executable, "-m", "pytest", "-s", *selection.deduplicate(targets)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert launch.stdout.count("BODY-EXECUTED") == 1
    empty = selection.UT + "empty/"
    write(tmp_path, empty + "test_empty.py")
    with pytest.raises(selection.RuleError, match="test_run.*removed"):
        selection.check_collection(tmp_path, {path, node.replace("[old]", "[removed]"), empty})
    with pytest.raises(selection.RuleError, match=empty):
        selection.check_collection(tmp_path, {folder, empty})


def test_bad_rules_fail_before_pytest(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=selection.PLAN_LOG.name)
    monkeypatch.setattr(selection, "ROOT", tmp_path)
    monkeypatch.setattr(selection, "changes_for", lambda *_: [("M", "corsi/change.py")])
    monkeypatch.setattr(selection, "inventory", lambda *_: {"corsi/change.py"})
    write(tmp_path, selection.RULES, "{")
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(selection.subprocess, "run", run)
    assert selection.main(["--run"]) == selection.RULE_FAILURE
    assert calls == []
    out = caplog.text
    assert "Rule validation failed" in out
    assert "pytest exit=" not in out


def test_gepa_recipe_change_selects_real_binding_test():
    path = "corsi/algorithm/gepa/recipe.yaml"
    test = selection.UT + "orchestration/test_recipe_stages.py"
    paths = selection.inventory(selection.ROOT)
    rules = selection.load_rules(selection.ROOT, paths)
    plan = selection.select(selection.ROOT, paths, [("M", path)], rules)
    assert plan.reasons[test] == {f"{path}: group gepa-recipe-operator-binding"}
    assert plan.targets == sorted({*rules["base"], test})


@pytest.mark.parametrize(
    "source,expected,unrelated",
    [
        ("corsi/substrate/model/model_prices.example.yaml", "substrate/test_pricing", "run/test_harness_selection"),
        (
            "corsi/lab/tools/rsi_lab_api.py",
            "plugins/rsi_lab/test_artifact_jobs",
            "harness/liteagent/test_resource_profiles",
        ),
        (
            "examples/searchqa/recipe.yaml",
            "examples/test_example_catalog_and_init",
            "run/test_worker_execution_binding",
        ),
        (
            "corsi/harness/jiuwenswarm/source/exclusions.yaml",
            "harness/jiuwenswarm/test_source_target",
            "adapters/test_swebench_workspace",
        ),
        (
            "corsi/substrate/defaults/ahe_workspace.yaml",
            "algorithm/ahe/operators/optimize/test_ahe_liteagent",
            "orchestration/test_recipe_stages",
        ),
        (
            "corsi/substrate/defaults/jiuwenswarm_task.yaml",
            "harness/jiuwenswarm/test_source_target",
            "adapters/test_swebench_workspace",
        ),
        (
            "corsi/substrate/defaults/swebench_workspace.yaml",
            "adapters/test_swebench_workspace",
            "harness/jiuwenswarm/test_source_target",
        ),
    ],
)
def test_repository_rules_run_related_dynamic_consumers(source, expected, unrelated):
    paths = selection.inventory(selection.ROOT)
    rules = selection.load_rules(selection.ROOT, paths)
    plan = selection.select(selection.ROOT, paths, [("M", source)], rules)

    reasons = plan.reasons[selection.UT + expected + ".py"]
    assert any(reason.startswith(f"{source}: group ") for reason in reasons)
    other = selection.UT + unrelated + ".py"
    assert plan.reasons.get(other, set()) == ({"base"} if other in rules["base"] else set())
    assert not plan.fallback
    assert selection.UT + expected + ".py" in plan.targets
    assert selection.UT not in plan.targets


def test_group_overlap_requires_every_trigger_to_select_all_targets(tmp_path):
    source = "corsi/example.py"
    target = "tests/unit_tests/test_example.py"
    extra = "tests/unit_tests/test_other.py"
    paths = {source, target, extra}
    for path in paths:
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
    group = {"sources": [source], "tests": [target]}
    with pytest.raises(selection.RuleError, match="groups.example"):
        selection.check_group_overlap(tmp_path, paths, {"example": group})
    group["tests"].append(extra)
    selection.check_group_overlap(tmp_path, paths, {"example": group})


@pytest.mark.parametrize(("count", "group_warning", "table_warning"), [(2, False, False), (3, True, True)])
def test_overlap_review_thresholds(tmp_path, count, group_warning, table_warning, caplog):
    target = "tests/unit_tests/test_consumer.py"
    sources = [f"corsi/source{i}.py" for i in range(15)]
    paths = {*sources, target}
    for path in paths:
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
    (tmp_path / target).write_text("".join(f"import corsi.source{i}\n" for i in range(count)))
    groups = {
        "feature": {"sources": sources[:5], "tests": [target]},
        "other": {"sources": sources[5:], "tests": [target]},
        "duplicate": {"sources": sources[:1] + sources[5:], "tests": [target]},
    }
    selection.check_group_overlap(tmp_path, paths, groups)
    warnings = caplog.text
    assert ("Review groups.feature" in warnings) == group_warning
    assert ("Review all groups" in warnings) == table_warning


def test_base_registers_node_ids_only(tmp_path, rules):
    folder = selection.UT + "demo/"
    paths = {folder + "test_sample.py", "corsi/source.py"}
    node = folder + "test_sample.py::test_one"
    rules["base"] = [node]
    write(tmp_path, selection.RULES, json.dumps(rules))
    assert selection.load_rules(tmp_path, paths)["base"] == [node]


@pytest.mark.parametrize("suffix", ["test_sample.py", ""])
def test_base_rejects_non_node_ids(tmp_path, rules, suffix):
    folder = selection.UT + "demo/"
    paths = {folder + "test_sample.py", "corsi/source.py"}
    rules["base"] = [folder + suffix]
    write(tmp_path, selection.RULES, json.dumps(rules))
    with pytest.raises(selection.RuleError, match="base:"):
        selection.load_rules(tmp_path, paths)


def test_ci_plan_uses_tested_commit_without_pytest(tmp_path, rules, monkeypatch):
    root = tmp_path / "repo"
    output = tmp_path / "plan.json"
    write(root, selection.RULES, json.dumps(rules))
    write(root, "corsi/source.py")

    def git(*args):
        return selection.git(root, *args).decode().strip()

    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.test")
    git("add", ".")
    git("commit", "-qm", "base")
    monkeypatch.setattr(selection, "ROOT", root)
    monkeypatch.setattr(selection, "check_collection", lambda *_: pytest.fail("unexpected collection"))
    for path, expected in [  # test-lint: allow-loop (sequential git commits in shared repo)
        ("docs/readme.md", [selection.DOCUMENT_UT]),
        (selection.ST + "test_changed.py", []),
    ]:
        write(root, path)
        git("add", ".")
        git("commit", "-qm", path)
        assert selection.main(["--ci-plan", str(output), "--base", "HEAD^", "--head", "HEAD"]) == 0
        plan = json.loads(output.read_text())
        assert plan["targets"] == expected
        assert plan["action"] == ("run" if expected else "skip")
    assert selection.main(["--ci-plan", str(output), "--head", "HEAD"]) == 0
    assert json.loads(output.read_text())["targets"] == [selection.UT]


@pytest.mark.parametrize(
    ("change", "extra"),
    [
        (("M", "docs/testing.md"), [selection.DOCUMENT_UT]),
        (("M", "corsi/harness/AGENTS.md"), [selection.DOCUMENT_UT]),
        (("M", ".agents/skills/corsi-dev/SKILL.md"), [selection.DOCUMENT_UT]),
        (("M", "plugins/rsi-lab/skills/rsi-lab/SKILL.md"), [selection.DOCUMENT_UT]),
        (("M", ".agents/skills/tool/run.py"), []),
        (("D", selection.ST + "test_removed.py"), []),
    ],
)
def test_non_product_changes_include_base(tmp_path, rules, change, extra):
    base = selection.UT + "test_common.py"
    rules["base"] = [base]
    plan = selection.select(tmp_path, {base}, [change], rules)
    assert plan.targets == sorted([base, *extra])
    assert plan.reasons[base] == {"base"}


def test_ci_uses_only_pr_changes(tmp_path, rules, monkeypatch, capsys, caplog):
    caplog.set_level(logging.INFO, logger=selection.PLAN_LOG.name)
    root = tmp_path / "repo"
    output = tmp_path / "plan.json"
    ut = selection.UT + "test_new.py"
    st = selection.ST + "test_pr.py"
    write(root, selection.RULES, json.dumps(rules))
    write(root, "corsi/source.py")
    write(root, "uv.lock", "original")
    git = selection.git
    git(root, "init", "-q")
    git(root, "config", "user.name", "test")
    git(root, "config", "user.email", "test@example.test")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    write(root, selection.DOCUMENT_UT, "def test_document(): pass\n")
    write(root, st, "def test_pr(): pass\n")
    write(root, "docs/test.md")
    git(root, "add", ".")
    git(root, "commit", "-qm", "PR")

    monkeypatch.setattr(selection, "ROOT", root)
    args = ["--ci-plan", str(output), "--base", "HEAD^", "--head", "HEAD"]
    (root / st).unlink()
    git(root, "add", "-u")
    write(root, "uv.lock", "installed")
    write(root, ut, "from pathlib import Path\ndef test_new(): Path(__file__).with_suffix('.ran').touch()\n")
    assert selection.main(args) == 0
    plan = json.loads(output.read_text())
    assert plan["targets"] == [selection.DOCUMENT_UT]
    assert plan["rule_error"] is None
    assert plan["changed_st"] == [st]
    assert selection.DOCUMENT_UT in plan["candidate_ut"]
    assert ut not in plan["candidate_ut"]
    assert not plan["fallback"]
    logged = caplog.text
    assert "Workspace change:" not in logged

    assert selection.main(["--ci-run", *args[2:]]) == 0
    assert not (root / ut).with_suffix(".ran").exists()

    write(root, st, "def test_pr(): pass\n")
    assert selection.main(["--ci-plan", str(output), "--head", "HEAD"]) == 0
    plan = json.loads(output.read_text())
    assert plan["targets"] == [selection.UT]
    assert plan["changed_st"] == []

    with pytest.raises(SystemExit) as exc:
        selection.main([*args[:-1], "HEAD^"])
    assert exc.value.code == 2
    assert "checked out HEAD" in capsys.readouterr().err


def test_rule_change_selects_old_and_new_group_tests(tmp_path, rules):
    source = "corsi/sample.py"
    before = selection.UT + "test_before.py"
    after = selection.UT + "test_after.py"
    selector_test = selection.UT + "scripts/test_select_ut.py"
    untouched = selection.UT + "test_unrelated.py"
    unchanged = {"sources": ["corsi/other.py"], "tests": [untouched]}
    old = {"groups": {"edit": {"sources": [source], "tests": [before]}, "other": unchanged}}
    rules["groups"] = {"edit": {"sources": [source], "tests": [after]}, "other": unchanged}
    paths = {selection.RULES, source, "corsi/other.py", before, after, selector_test, untouched}
    write(tmp_path, selection.RULES, json.dumps(rules))
    plan = selection.plan_for(tmp_path, paths, [("M", selection.RULES)], collect=False, previous=old)
    assert plan.targets == sorted([before, after, selector_test])
    assert not plan.unmatched


def test_local_conftest_and_unmapped_dependencies(tmp_path, rules):
    local = selection.UT + "demo/"
    base = selection.UT + "test_base.py"
    rules["base"] = [base]
    paths = {local + "conftest.py", local + "test_example.py", base, "uv.lock", "pyproject.toml"}
    for path in paths:
        write(tmp_path, path)
    plan_unmapped = selection.select(tmp_path, paths, [("M", local + "conftest.py"), ("M", "uv.lock")], rules)
    assert plan_unmapped.targets == sorted([local, base])
    assert plan_unmapped.unmatched == ["uv.lock"]

    plan_shared = selection.select(tmp_path, paths, [("M", "pyproject.toml")], rules)
    assert plan_shared.targets == [selection.UT]
    assert plan_shared.fallback


@pytest.mark.parametrize("old_rules", [[], {"base": [], "groups": {"broken": 1}}])
def test_ci_can_repair_invalid_baseline_rules(tmp_path, monkeypatch, caplog, old_rules):
    target = selection.UT + "test_example.py"
    target_node = target + "::test_example"
    write(tmp_path, target, "def test_example(): pass\n")
    write(tmp_path, selection.RULES, json.dumps(old_rules))
    git = selection.git
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "test")
    git(tmp_path, "config", "user.email", "test@example.test")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "invalid baseline")
    write(tmp_path, selection.RULES, json.dumps({"base": [target_node], "groups": {}}))
    git(tmp_path, "commit", "-qam", "repair rules")
    monkeypatch.setattr(selection, "ROOT", tmp_path)
    output = tmp_path / "plan.json"
    assert selection.main(["--ci-plan", str(output), "--base", "HEAD^", "--head", "HEAD"]) == 0
    plan = json.loads(output.read_text())
    assert plan["targets"] == [target_node]
    assert plan["rule_error"] is None
    assert "Ignoring invalid baseline rules" in caplog.text


def test_st_changes_are_recorded_in_system_without_polluting_ut_targets(tmp_path):
    base = selection.UT + "test_base.py"
    st_target = selection.ST + "test_replay.py"
    source = "corsi/mod.py"
    for path in (base, st_target, source):
        write(tmp_path, path)
    paths = {base, st_target, source, "docs/testing.md"}
    rules = {"base": [base], "groups": {}}

    doc_plan = selection.select(tmp_path, paths, [("M", "docs/testing.md")], rules)
    assert doc_plan.targets == sorted([base, selection.DOCUMENT_UT])

    product_plan = selection.select(tmp_path, paths, [("M", source)], rules)
    assert st_target not in product_plan.targets
    assert product_plan.targets == [base]

    st_plan = selection.select(tmp_path, paths, [("M", st_target)], rules)
    assert st_plan.targets == [base]
    assert st_plan.system == {st_target}
    assert st_plan.unmatched == []


def test_legacy_replay_e2e_key_is_ignored_for_historical_snapshots(tmp_path):
    base_node = selection.UT + "test_base.py::test_invariant"
    st_target = selection.ST + "test_legacy_smoke.py"
    paths = {base_node.partition("::")[0]}
    write(tmp_path, selection.RULES, json.dumps({"base": [base_node], "replay_e2e": [st_target], "groups": {}}))
    loaded = selection.load_rules(tmp_path, paths)
    assert loaded == {"base": [base_node], "groups": {}}


def test_base_and_groups_cannot_overlap(tmp_path, rules):
    folder = selection.UT + "demo/"
    base_file = folder + "test_shared.py"
    other_file = selection.UT + "other/test_other.py"
    source = "corsi/source.py"
    paths = {base_file, other_file, source}
    write(tmp_path, source)
    write(tmp_path, base_file)
    write(tmp_path, other_file)

    rules["base"] = [base_file + "::test_invariant"]
    rules["groups"] = {
        "disjoint_file": {"sources": [source], "tests": [other_file]},
        "disjoint_sibling": {"sources": [source], "tests": [base_file + "::test_feature"]},
        "disjoint_prefix": {"sources": [source], "tests": [base_file + "::test_invariant_extra"]},
    }
    write(tmp_path, selection.RULES, json.dumps(rules))
    loaded = selection.load_rules(tmp_path, paths)
    assert loaded["base"] == [base_file + "::test_invariant"]

    selected = selection.select(tmp_path, paths, [("M", source)], loaded)
    assert selected.targets == sorted(
        [
            base_file + "::test_invariant",
            base_file + "::test_feature",
            base_file + "::test_invariant_extra",
            other_file,
        ]
    )

    rules["base"] = [base_file + "::test_param[a]"]
    rules["groups"] = {"disjoint_param": {"sources": [source], "tests": [base_file + "::test_param[b]"]}}
    write(tmp_path, selection.RULES, json.dumps(rules))
    assert selection.load_rules(tmp_path, paths)["groups"]["disjoint_param"]["tests"] == [
        base_file + "::test_param[b]"
    ]


@pytest.mark.parametrize(
    ("base_suffixes", "overlap_suffix"),
    [
        (["::test_invariant"], ""),
        (["::test_invariant"], "/"),
        (["::test_invariant"], "::test_invariant"),
        (["::test_param"], "::test_param[a]"),
        (["::test_param[a]"], "::test_param"),
        (["::TestSuite"], "::TestSuite::test_case"),
        (["::TestSuite::test_case"], "::TestSuite"),
        (["::test_first", "::test_second"], "::test_second"),
    ],
)
def test_base_and_groups_reject_overlap(tmp_path, rules, base_suffixes, overlap_suffix):
    folder = selection.UT + "demo/"
    base_file = folder + "test_shared.py"
    other_file = selection.UT + "other/test_other.py"
    source = "corsi/source.py"
    paths = {base_file, other_file, source}
    write(tmp_path, source)
    write(tmp_path, base_file)
    write(tmp_path, other_file)
    rules["base"] = [base_file + suffix for suffix in base_suffixes]
    overlapping_target = folder if overlap_suffix == "/" else base_file + overlap_suffix
    rules["groups"] = {"overlap": {"sources": [source], "tests": [overlapping_target]}}
    write(tmp_path, selection.RULES, json.dumps(rules))
    with pytest.raises(selection.RuleError, match=r"groups\.overlap\.tests.*overlaps with base target"):
        selection.load_rules(tmp_path, paths)


def test_group_rejects_node_in_sources_or_directory(tmp_path, rules):
    folder = selection.UT + "demo/"
    test_file = folder + "test_shared.py"
    source = "corsi/source.py"
    paths = {test_file, source}

    rules["groups"] = {"bad_source": {"sources": [source + "::func"], "tests": [test_file]}}
    write(tmp_path, selection.RULES, json.dumps(rules))
    with pytest.raises(selection.RuleError, match=r"groups\.bad_source\.sources: invalid repository path or node"):
        selection.load_rules(tmp_path, paths)

    rules["groups"] = {"bad_dir_node": {"sources": [source], "tests": [folder + "::test_case"]}}
    write(tmp_path, selection.RULES, json.dumps(rules))
    with pytest.raises(selection.RuleError, match=r"groups\.bad_dir_node\.tests: expected a UT target"):
        selection.load_rules(tmp_path, paths)


def test_deduplicate_and_removed_group_node_fallback(tmp_path, rules):
    test_file = selection.UT + "demo/test_shared.py"
    sibling_a = test_file + "::test_a"
    sibling_b = test_file + "::test_b"
    param_child = test_file + "::test_a[p1]"
    suite = test_file + "::TestSuite"
    method = suite + "::test_m"
    assert selection.deduplicate([sibling_b, sibling_a, param_child, suite, method]) == sorted(
        [sibling_a, sibling_b, suite]
    )

    source = "corsi/sample.py"
    old_node = test_file + "::test_old"
    new_node = test_file + "::test_new"
    selector_test = selection.UT + "scripts/test_select_ut.py"
    old = {"groups": {"edit": {"sources": [source], "tests": [old_node]}}}
    rules["groups"] = {"edit": {"sources": [source], "tests": [new_node]}}
    paths = {selection.RULES, source, test_file, selector_test}
    write(tmp_path, selection.RULES, json.dumps(rules))
    plan = selection.plan_for(tmp_path, paths, [("M", selection.RULES)], collect=False, previous=old)
    assert plan.targets == sorted([test_file, selector_test])


def test_two_hop_truncates_cross_subsystem_and_hub_fanout(tmp_path, rules):
    same_leaf = "corsi/kernel/a.py"
    same_mid = "corsi/kernel/b.py"
    same_test = selection.UT + "kernel/test_b.py"

    cross_src = "corsi/contracts/models.py"
    cross_mid = "corsi/kernel/service.py"
    cross_test = selection.UT + "kernel/test_service.py"

    hub_leaf = "corsi/kernel/leaf.py"
    hub_mid = "corsi/kernel/hub.py"
    hub_tests = [f"{selection.UT}kernel/test_hub_{i}.py" for i in range(selection.HUB_FANOUT_LIMIT + 1)]

    write(tmp_path, same_leaf, "VALUE = 1\n")
    write(tmp_path, same_mid, "import corsi.kernel.a\n")
    write(tmp_path, same_test, "import corsi.kernel.b\ndef test_b(): pass\n")
    write(tmp_path, cross_src, "MODEL = 1\n")
    write(tmp_path, cross_mid, "import corsi.contracts.models\n")
    write(tmp_path, cross_test, "import corsi.kernel.service\ndef test_s(): pass\n")
    write(tmp_path, hub_leaf, "LEAF = 1\n")
    write(tmp_path, hub_mid, "import corsi.kernel.leaf\n")
    for hub_test in hub_tests:
        write(tmp_path, hub_test, "import corsi.kernel.hub\ndef test_h(): pass\n")

    paths = {same_leaf, same_mid, same_test, cross_src, cross_mid, cross_test, hub_leaf, hub_mid, *hub_tests}

    same_plan = selection.select(tmp_path, paths, [("M", same_leaf)], rules)
    assert same_test in same_plan.targets

    cross_plan = selection.select(tmp_path, paths, [("M", cross_src)], rules)
    assert cross_test not in cross_plan.targets

    hub_leaf_plan = selection.select(tmp_path, paths, [("M", hub_leaf)], rules)
    assert not any(t in hub_leaf_plan.targets for t in hub_tests)

    hub_direct_plan = selection.select(tmp_path, paths, [("M", hub_mid)], rules)
    assert all(t in hub_direct_plan.targets for t in hub_tests)


def test_swebench_subdir_yaml_selects_public_research_recipes_test():
    new_recipe = "examples/swebench/team/new.yaml"
    expected_test = selection.UT + "experiments/test_public_research_recipes.py"
    paths = selection.inventory(selection.ROOT) | {new_recipe}
    rules = selection.load_rules(selection.ROOT, paths)
    plan = selection.select(selection.ROOT, paths, [("A", new_recipe)], rules)
    assert expected_test in plan.targets
    assert f"{new_recipe}: group swebench-experiment-inputs" in plan.reasons[expected_test]


def test_swarm_rsi_yaml_selects_public_research_recipes_test():
    recipe = "examples/swarm_rsi/jiuwenswarm-session-team-baseline-smoke.yaml"
    expected_test = selection.UT + "experiments/test_public_research_recipes.py"
    paths = selection.inventory(selection.ROOT)
    rules = selection.load_rules(selection.ROOT, paths)
    plan = selection.select(selection.ROOT, paths, [("M", recipe)], rules)
    assert expected_test in plan.targets
    assert f"{recipe}: group swarm-rsi-experiment-inputs" in plan.reasons[expected_test]
    assert recipe not in plan.unmatched


def test_readme_exempt_does_not_bypass_runtime_markdown():
    paths = selection.inventory(selection.ROOT)
    rules = selection.load_rules(selection.ROOT, paths)
    readme_plan = selection.select(
        selection.ROOT,
        paths,
        [
            ("M", "corsi/algorithm/darwinx/README.md"),
            ("M", "corsi/algorithm/darwinx/README.zh.md"),
        ],
        rules,
    )
    assert not readme_plan.product
    assert not readme_plan.fallback
    assert not readme_plan.unmatched
    assert set(readme_plan.targets) == {selection.DOCUMENT_UT, *rules["base"]}
    assert "corsi/algorithm/darwinx/README.md: documentation" in readme_plan.reasons[selection.DOCUMENT_UT]

    assert not selection.documentation("examples/swebench/team/prompts/system.md")
    assert not selection.documentation("examples/swebench/team/skills/team_repair/SKILL.md")
    runtime_plan = selection.select(
        selection.ROOT,
        paths,
        [("M", "examples/swebench/team/prompts/system.md")],
        rules,
    )
    assert runtime_plan.product


def test_build_pytest_command_ci_stays_fixed(monkeypatch):
    monkeypatch.setattr(selection.selection_common, "default_local_jobs", lambda: 8)
    monkeypatch.setattr(selection.selection_common, "has_xdist", lambda: False)
    cmd = selection.build_pytest_command(
        [selection.UT + "test_a.py"],
        ci_run=True,
        pytest_options=["--cov=corsi", "--timeout=60"],
        jobs=6,
        verbose=False,
    )
    assert cmd == [
        selection.sys.executable,
        "-m",
        "pytest",
        "-v",
        "-n",
        "2",
        "--dist=worksteal",
        "--cov=corsi",
        "--timeout=60",
        "--",
        selection.UT + "test_a.py",
    ]


def test_build_pytest_command_local_defaults_and_overrides(monkeypatch):
    monkeypatch.setattr(selection.selection_common, "default_local_jobs", lambda: 6)
    monkeypatch.setattr(selection.selection_common, "has_xdist", lambda: True)
    py = selection.sys.executable
    file_target = selection.UT + "test_a.py"
    node_a = file_target + "::test_one"
    node_b = file_target + "::test_two"

    assert selection.build_pytest_command([file_target], ci_run=False) == [
        py, "-m", "pytest", "-q", "-n", "6", "--dist=worksteal", "--", file_target,
    ]
    assert selection.build_pytest_command([selection.UT], ci_run=False) == [
        py, "-m", "pytest", "-q", "-n", "6", "--dist=worksteal", "--", selection.UT,
    ]
    assert selection.build_pytest_command([node_a], ci_run=False) == [
        py, "-m", "pytest", "-q", "--", node_a,
    ]
    assert selection.build_pytest_command([node_a, node_b], ci_run=False) == [
        py, "-m", "pytest", "-q", "-n", "2", "--dist=worksteal", "--", node_a, node_b,
    ]
    assert selection.build_pytest_command([file_target], ci_run=False, jobs=1) == [
        py, "-m", "pytest", "-q", "--", file_target,
    ]
    assert selection.build_pytest_command([file_target], ci_run=False, jobs=4, verbose=True) == [
        py, "-m", "pytest", "-v", "-n", "4", "--dist=worksteal", "--", file_target,
    ]
    assert selection.build_pytest_command([file_target], ci_run=False, pytest_options=["-x", "--lf"]) == [
        py, "-m", "pytest", "-q", "-n", "6", "--dist=worksteal", "-x", "--lf", "--", file_target,
    ]
    assert selection.build_pytest_command([file_target], ci_run=False, pytest_options=["-v", "-n", "0"]) == [
        py, "-m", "pytest", "-v", "-n", "0", "--", file_target,
    ]
    assert selection.build_pytest_command(
        [file_target], ci_run=False, pytest_options=["--verbose", "--numprocesses=2"]
    ) == [
        py, "-m", "pytest", "--verbose", "--numprocesses=2", "--", file_target,
    ]
    assert selection.build_pytest_command([file_target], ci_run=False, pytest_options=["-nauto"]) == [
        py, "-m", "pytest", "-q", "-nauto", "--", file_target,
    ]

    monkeypatch.setattr(selection.selection_common, "has_xdist", lambda: False)
    assert selection.build_pytest_command([file_target], ci_run=False, jobs=4) == [
        py, "-m", "pytest", "-q", "--", file_target,
    ]


def test_main_local_run_flags_and_logging(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=selection.PLAN_LOG.name)
    source = "corsi/change.py"
    ut = selection.UT + "test_change.py"
    write(tmp_path, source, "VALUE = 1\n")
    write(tmp_path, ut, "import corsi.change\ndef test_change(): pass\n")
    write(tmp_path, selection.RULES, json.dumps({"base": [], "groups": {}}))
    monkeypatch.setattr(selection, "ROOT", tmp_path)
    monkeypatch.setattr(selection, "changes_for", lambda *_: [("M", source)])
    monkeypatch.setattr(selection, "inventory", lambda *_: {source, ut, selection.RULES})
    monkeypatch.setattr(selection, "check_collection", lambda *_: None)
    monkeypatch.setattr(selection.selection_common, "default_local_jobs", lambda: 5)
    monkeypatch.setattr(selection.selection_common, "has_xdist", lambda: True)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(selection.subprocess, "run", fake_run)

    caplog.clear()
    assert selection.main(["--run"]) == 0
    assert calls[-1] == [selection.sys.executable, "-m", "pytest", "-q", "-n", "5", "--dist=worksteal", "--", ut]
    assert "<- " not in caplog.text
    assert f"Execution targets: {[ut]!r}" in caplog.text

    caplog.clear()
    assert selection.main(["--run", "-v"]) == 0
    assert calls[-1] == [selection.sys.executable, "-m", "pytest", "-v", "-n", "5", "--dist=worksteal", "--", ut]
    assert f"{ut!r} <- {source}: direct import" in caplog.text

    assert selection.main(["--run", "--jobs", "3", "--", "-x"]) == 0
    assert calls[-1] == [
        selection.sys.executable, "-m", "pytest", "-q", "-n", "3", "--dist=worksteal", "-x", "--", ut,
    ]


@pytest.mark.parametrize(
    "argv",
    [
        ["--run", "--jobs", "0"],
        ["--ci-run", "--head", "HEAD", "--jobs", "2"],
        ["--preview", "--jobs", "2"],
        ["--preview", "-v"],
        ["--preview", "--", "-x"],
    ],
)
def test_main_rejects_invalid_run_option_combinations(argv):
    with pytest.raises(SystemExit) as exc:
        selection.main(argv)
    assert exc.value.code == 2


def test_scripts_root_and_plugin_hyphen_mirror():
    assert "scripts/" in selection.CODE_ROOTS
    assert selection.shared("pyproject.toml")
    assert selection.mirror("plugins/rsi-lab/server.py") == (
        "tests/unit_tests/plugins/rsi_lab/test_server.py"
    )
    assert selection.mirror("scripts/foo/bar.py") == (
        "tests/unit_tests/scripts/foo/test_bar.py"
    )


def test_repo_has_no_unmatched_core_code_or_orphan_uts():
    root = selection.ROOT
    paths = selection.inventory(root)
    rules = selection.load_rules(root, paths)
    assert selection.unmatched_code_files(root, paths, rules, roots=("corsi/", "plugins/", "scripts/")) == []
    assert selection.orphan_ut_files(root, paths, rules) == []


def test_changes_for_uses_merge_base_when_base_branch_advances(tmp_path):
    def git(*args):
        return selection.git(tmp_path, *args)

    git("init", "-q")
    git("config", "user.email", "tests@example.invalid")
    git("config", "user.name", "selection test")
    write(tmp_path, "corsi/other.py", "value = 1\n")
    write(tmp_path, "corsi/mine.py", "value = 1\n")
    git("add", ".")
    git("commit", "-qm", "common")
    common = selection.resolve(tmp_path, "HEAD")

    git("checkout", "-qb", "base-branch")
    write(tmp_path, "corsi/other.py", "value = 2\n")
    git("commit", "-qam", "upstream advance")
    base_sha = selection.resolve(tmp_path, "HEAD")

    git("checkout", "-qb", "feature-branch", common)
    write(tmp_path, "corsi/mine.py", "value = 2\n")
    git("commit", "-qam", "feature edit")
    feature_sha = selection.resolve(tmp_path, "HEAD")

    assert selection.changes_for(tmp_path, base_sha, feature_sha) == [("M", "corsi/mine.py")]


def test_local_run_returns_zero_on_empty_diff_while_ci_still_errors(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=selection.PLAN_LOG.name)

    def git(*args):
        return selection.git(tmp_path, *args)

    git("init", "-q")
    git("config", "user.email", "tests@example.invalid")
    git("config", "user.name", "selection test")
    write(tmp_path, selection.RULES, json.dumps({"base": [], "groups": {}}))
    git("add", ".")
    git("commit", "-qm", "clean base")

    monkeypatch.setattr(selection, "ROOT", tmp_path)
    assert selection.main(["--run"]) == 0
    assert "No local changes detected" in caplog.text

    with pytest.raises(SystemExit) as exc:
        selection.main(["--ci-plan", str(tmp_path / "plan.json"), "--base", "HEAD", "--head", "HEAD"])
    assert exc.value.code == 2
