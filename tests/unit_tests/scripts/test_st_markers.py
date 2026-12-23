# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Collection-time contract tests ensuring every system test declares a tier marker."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TIER_MARKERS = ("replay_e2e", "live_env")
ALLOWLISTED_HTTP_HANDLER_FILES = frozenset(
    {
        "tests/system_tests/adapters/target/harness/test_liteagent_jev_context.py",
        "tests/system_tests/harness/jiuwenswarm/jiuwenswarm_lifecycle.py",
        "tests/system_tests/substrate/sandbox/test_egress_proxy_replay_e2e.py",
    }
)

_COLLECTOR = """
import json
import pytest
import sys

class Collector:
    def pytest_collection_finish(self, session):
        records = []
        for item in session.items:
            markers = [m for m in ("replay_e2e", "live_env") if item.get_closest_marker(m) is not None]
            records.append((item.nodeid, markers))
        with open(sys.argv[1], "w", encoding="utf-8") as output:
            json.dump(records, output)

sys.exit(pytest.main(["-o", "addopts=", "--collect-only", "-q", "tests/system_tests/"], plugins=[Collector()]))
"""


def _matching_markers(records: list[tuple[str, list[str]]], target: str) -> list[list[str]]:
    if "::" in target:
        return [
            markers
            for nodeid, markers in records
            if nodeid == target or nodeid.startswith((target + "[", target + "::"))
        ]
    return [markers for nodeid, markers in records if nodeid.partition("::")[0] == target]


def test_every_system_test_declares_a_single_tier_marker() -> None:
    """Verify ST tier markers once and cross-check st_selection.json and ut_selection.json."""
    with tempfile.TemporaryDirectory(prefix="corsi-st-markers-") as tmp:
        report = Path(tmp) / "markers.json"
        result = subprocess.run(
            [sys.executable, "-c", _COLLECTOR, str(report)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"pytest collection failed:\n{result.stdout}\n{result.stderr}"
        records = json.loads(report.read_text(encoding="utf-8"))

    assert records, "Expected at least one collected system test"
    unmarked = [nodeid for nodeid, markers in records if not markers]
    both = [nodeid for nodeid, markers in records if len(markers) > 1]
    assert not unmarked, f"Unmarked system tests ({len(unmarked)}): {unmarked[:10]}"
    assert not both, f"Dual-marked system tests ({len(both)}): {both[:10]}"

    import scripts.select_st as st

    st_rules = st.load_st_rules(ROOT, repo_paths=st.repo_inventory(ROOT))
    mismatches = [
        f"{name}.{tier}: {target}"
        for name, group in st_rules["groups"].items()
        for tier in TIER_MARKERS
        for target in group[tier]
        if not any(tier in markers for markers in _matching_markers(records, target))
    ]
    assert not mismatches, f"st_selection.json tier mismatches: {mismatches}"

    ut_rules = json.loads((ROOT / "scripts/ut_selection.json").read_text(encoding="utf-8"))
    assert "replay_e2e" not in ut_rules, "scripts/ut_selection.json must stay UT-only; ci_smoke belongs in st_selection.json"

    ci_mismatches = []
    for target in st_rules.get("ci_smoke", ()):
        matched = _matching_markers(records, target)
        if not matched or not all("replay_e2e" in markers for markers in matched):
            ci_mismatches.append(target)
    assert not ci_mismatches, f"st_selection.json ci_smoke tier mismatches: {ci_mismatches}"


def test_system_tests_do_not_define_adhoc_llm_http_stubs() -> None:
    """Only explicitly allowlisted non-LLM/pause-sync helpers may subclass BaseHTTPRequestHandler."""
    found: set[str] = set()
    for path in sorted((ROOT / "tests/system_tests").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for base in node.bases:
                name = base.id if isinstance(base, ast.Name) else getattr(base, "attr", None)
                if name == "BaseHTTPRequestHandler":
                    found.add(path.relative_to(ROOT).as_posix())
    unexpected = sorted(found - ALLOWLISTED_HTTP_HANDLER_FILES)
    assert not unexpected, (
        f"Unexpected BaseHTTPRequestHandler stubs in system_tests: {unexpected}. "
        "Use tests.support.replay (dynamic_replay_server / cassette templates) instead."
    )
