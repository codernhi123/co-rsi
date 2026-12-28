# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for local first-class frontend test selection (zero real Node.js dependency)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from scripts import select_fe

ROOT = Path(__file__).resolve().parents[3]


def _write(tmp_path: Path, rel: str, content: str = "") -> Path:
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


@pytest.mark.unit
def test_real_fe_selection_rules_are_valid() -> None:
    paths = select_fe.repo_inventory(ROOT)
    rules = select_fe.load_fe_rules(ROOT, paths)
    assert rules["version"] == 1
    assert "rsi-lab-frontend" in rules["groups"]
    assert "rsi-lab-frontend-unit" in rules["groups"]
    assert "rsi-lab-host-bridge-unit" in rules["groups"]
    assert "rsi-lab-browser-smoke" in rules["groups"]
    assert "rsi-lab-cli" in rules["groups"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "asset",
    [
        "corsi/lab/static/agent-view.js",
        "corsi/lab/static/agent-view.css",
        "corsi/lab/static/agent.js",
        "corsi/lab/static/assistant-store.js",
        "corsi/lab/static/experiment-assistant.js",
        "corsi/lab/static/experiment-assistant.css",
        "corsi/lab/static/tokens.css",
    ],
)
def test_real_fe_selection_maps_static_assets(asset: str) -> None:
    paths = select_fe.repo_inventory(ROOT)
    rules = select_fe.load_fe_rules(ROOT, paths)
    plan = select_fe.plan_fe_tests([("M", asset)], rules)
    assert "tests/frontend/unit/rsi_lab_frontend.cjs" in plan.targets, asset
    assert "tests/frontend/browser/smoke.test.mjs" in plan.targets, asset


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad_payload",
    [
        "{}",
        json.dumps({"version": 2, "groups": {}}),
        json.dumps({"version": 1, "groups": {}}),
        json.dumps(
            {
                "version": 1,
                "groups": {
                    "g": {"tier": "bogus", "sources": ["a.js"], "tests": ["t.cjs"]},
                },
            }
        ),
        json.dumps(
            {
                "version": 1,
                "groups": {
                    "g": {"tier": "unit", "sources": ["../escape.js"], "tests": ["t.cjs"]},
                },
            }
        ),
        json.dumps(
            {
                "version": 1,
                "groups": {
                    "g": {"tier": "unit", "sources": ["a.js"], "tests": ["tests/not_js.py"]},
                },
            }
        ),
        json.dumps(
            {
                "version": 1,
                "groups": {
                    "g": {"tier": "unit", "sources": ["a.js"], "tests": ["tests/dir/"]},
                },
            }
        ),
    ],
)
def test_parse_fe_rules_rejects_invalid_schema(bad_payload: str) -> None:
    with pytest.raises(select_fe.RuleError):
        select_fe.parse_fe_rules(bad_payload)


@pytest.mark.unit
def test_parse_fe_rules_rejects_duplicate_keys() -> None:
    content = (
        '{"version": 1, "groups": {"a": {"tier": "unit", "sources": ["x.js"], "tests": ["t.cjs"]}, '
        '"a": {"tier": "unit", "sources": ["y.js"], "tests": ["t2.cjs"]}}}'
    )
    with pytest.raises(select_fe.RuleError, match="duplicate"):
        select_fe.parse_fe_rules(content)


@pytest.mark.unit
def test_plan_fe_tests_selection_tier_all_and_unmatched() -> None:
    rules = select_fe.parse_fe_rules(
        json.dumps(
            {
                "version": 1,
                "groups": {
                    "fe-unit": {
                        "tier": "unit",
                        "sources": ["corsi/lab/static/", "tests/frontend/unit/fe.cjs"],
                        "tests": ["tests/frontend/unit/fe.cjs"],
                    },
                    "fe-int": {
                        "tier": "integration",
                        "sources": ["plugins/rsi-lab/tools/cli.cjs", "tests/plugins/rsi_lab/cli.cjs"],
                        "tests": ["tests/plugins/rsi_lab/cli.cjs"],
                    },
                },
            }
        )
    )

    plan_src = select_fe.plan_fe_tests([("M", "corsi/lab/static/app.js")], rules)
    assert plan_src.targets == ["tests/frontend/unit/fe.cjs"]
    assert plan_src.unmatched_fe == []

    plan_test_self = select_fe.plan_fe_tests([("M", "tests/plugins/rsi_lab/cli.cjs")], rules)
    assert plan_test_self.targets == ["tests/plugins/rsi_lab/cli.cjs"]

    plan_tier = select_fe.plan_fe_tests([], rules, tier="unit", select_all=True)
    assert plan_tier.targets == ["tests/frontend/unit/fe.cjs"]

    plan_infra = select_fe.plan_fe_tests([("M", "scripts/fe_selection.json")], rules)
    assert plan_infra.targets == ["tests/frontend/unit/fe.cjs", "tests/plugins/rsi_lab/cli.cjs"]

    plan_unmatched = select_fe.plan_fe_tests([("A", "plugins/rsi-lab/frontend/new-widget.js")], rules)
    assert plan_unmatched.targets == []
    assert plan_unmatched.unmatched_fe == ["plugins/rsi-lab/frontend/new-widget.js"]

    plan_unmatched_fe_test = select_fe.plan_fe_tests([("A", "tests/frontend/new-unregistered.test.mjs")], rules)
    assert plan_unmatched_fe_test.targets == []
    assert plan_unmatched_fe_test.unmatched_fe == ["tests/frontend/new-unregistered.test.mjs"]


@pytest.mark.unit
def test_run_fe_tests_fails_closed_when_node_missing(tmp_path: Path) -> None:
    plan = select_fe.FePlan(
        targets=["tests/frontend/unit/rsi_lab_frontend.cjs"],
        tiers_by_target={"tests/frontend/unit/rsi_lab_frontend.cjs": "unit"},
    )
    assert select_fe.run_fe_tests(tmp_path, plan, node="") == 1


@pytest.mark.unit
def test_run_fe_tests_with_stub_reports_and_propagates_exit(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _write(tmp_path, "tests/a.cjs", "")
    _write(tmp_path, "tests/b.cjs", "")
    stub_ok = _write(tmp_path, "node_ok.py", f"#!{sys.executable}\nimport sys\nsys.exit(0)\n")
    stub_ok.chmod(0o755)
    stub_fail = _write(tmp_path, "node_fail.py", f"#!{sys.executable}\nimport sys\nsys.exit(3)\n")
    stub_fail.chmod(0o755)

    plan = select_fe.FePlan(
        targets=["tests/a.cjs", "tests/b.cjs"],
        tiers_by_target={"tests/a.cjs": "unit", "tests/b.cjs": "integration"},
    )
    with caplog.at_level("INFO", logger=select_fe.OUT_LOG.name):
        rc_ok = select_fe.run_fe_tests(tmp_path, plan, report=True, node=str(stub_ok))
    assert rc_ok == 0
    assert "FE Commit:" in caplog.text
    assert "| `tests/a.cjs` | unit | passed |" in caplog.text
    assert "| `tests/b.cjs` | integration | passed |" in caplog.text

    rc_fail = select_fe.run_fe_tests(tmp_path, plan, report=True, node=str(stub_fail))
    assert rc_fail == 3


@pytest.mark.unit
def test_browser_tier_selection_hint_and_fail_closed_prereqs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    rules = select_fe.parse_fe_rules(
        json.dumps(
            {
                "version": 1,
                "groups": {
                    "fe-unit": {
                        "tier": "unit",
                        "sources": ["corsi/lab/frontend/src/"],
                        "tests": ["tests/frontend/unit/format.test.mjs"],
                    },
                    "fe-browser": {
                        "tier": "browser",
                        "sources": ["corsi/lab/frontend/src/", "tests/frontend/browser/"],
                        "tests": ["tests/frontend/browser/smoke.test.mjs"],
                    },
                },
            }
        )
    )
    plan_all = select_fe.plan_fe_tests([("M", "corsi/lab/frontend/src/main.js")], rules, tier="all")
    assert plan_all.targets == [
        "tests/frontend/browser/smoke.test.mjs",
        "tests/frontend/unit/format.test.mjs",
    ]
    plan_browser = select_fe.plan_fe_tests([("M", "corsi/lab/frontend/src/main.js")], rules, tier="browser")
    assert plan_browser.targets == ["tests/frontend/browser/smoke.test.mjs"]

    plan_unmatched = select_fe.plan_fe_tests([("A", "corsi/lab/frontend/README.md")], rules)
    assert plan_unmatched.unmatched_fe == ["corsi/lab/frontend/README.md"]

    stub_ok = _write(tmp_path, "node_ok.py", f"#!{sys.executable}\nimport sys\nsys.exit(0)\n")
    stub_ok.chmod(0o755)
    assert (
        select_fe.run_fe_tests(
            tmp_path,
            plan_browser,
            node=str(stub_ok),
            has_playwright=False,
            browser="",
        )
        == 1
    )
    assert "FE_PLAYWRIGHT_MISSING" in caplog.text
    assert "FE_BROWSER_MISSING" in caplog.text

    monkeypatch.setattr(select_fe, "ROOT", tmp_path)
    monkeypatch.setattr(select_fe, "repo_inventory", lambda _root: set())
    monkeypatch.setattr(select_fe, "load_fe_rules", lambda _root, _paths: rules)
    monkeypatch.setattr(select_fe, "changes_for", lambda _root, _base, _head: [("M", "corsi/lab/frontend/src/a.js")])
    captured: list[list[str]] = []

    def fake_run_fe_tests(_root: Path, plan: select_fe.FePlan, *, report: bool = False) -> int:
        captured.append(plan.targets)
        assert report is False
        return 0

    monkeypatch.setattr(select_fe, "run_fe_tests", fake_run_fe_tests)
    caplog.clear()
    with caplog.at_level("INFO", logger=select_fe.OUT_LOG.name):
        assert select_fe.main(["--run"]) == 0
    assert captured == [["tests/frontend/unit/format.test.mjs"]]
    assert "npm run test:browser" in caplog.text

    captured.clear()
    assert select_fe.main(["--run", "--tier", "browser"]) == 0
    assert captured == [["tests/frontend/browser/smoke.test.mjs"]]
