# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for the corsi-doc-writing soft drift audit helper."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "audit_doc_drift.py"


def _write(root: Path, rel: str, content: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _run_audit(root: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), *extra],
        capture_output=True,
        text=True,
        check=False,
    )


class TestAuditDocDrift(unittest.TestCase):
    """Verify soft drift audit detection and skip rules."""

    def test_audit_env_vars_detects_unknown_and_skips_wildcards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            _write(tmp_path, "corsi/sample.py", 'ENV = "CORSI_DEFINED_VAR"\n')
            _write(
                tmp_path,
                "docs/zh/install.md",
                "Use `CORSI_DEFINED_VAR`, `CORSI_BROKER_MAX_*`, `checkout_env: CORSI_CUSTOM_KEY`, "
                "and `CORSI_UNKNOWN_DOC_VAR`.\n",
            )
            _write(tmp_path, "examples/demo/README.md", "Optional `CORSI_DEMO_ONLY`.\n")

            proc = _run_audit(tmp_path, "--format", "json", "--only", "env")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(list(data.keys()), ["env_vars"])
            names = {item["var"] for item in data["env_vars"]}
            self.assertIn("CORSI_UNKNOWN_DOC_VAR", names)
            self.assertIn("CORSI_DEMO_ONLY", names)
            self.assertNotIn("CORSI_DEFINED_VAR", names)
            self.assertNotIn("CORSI_BROKER_MAX_", names)
            self.assertNotIn("CORSI_CUSTOM_KEY", names)

    def test_audit_inline_cli_flags_bad_inline_and_skips_shorthand_and_fences(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            _write(
                tmp_path,
                "docs/zh/guide.md",
                "Shorthand `corsi run --resume` and prose `corsi run`.\n"
                "Bad inline: `corsi run --output runs/x --bad-flag 1`.\n"
                "Placeholder: `corsi run --config <path>`.\n\n"
                "```sh\ncorsi run --output runs/x --fenced-bad 1\n```\n",
            )

            proc = _run_audit(tmp_path, "--format", "json", "--only", "inline_cli")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            items = json.loads(proc.stdout)["inline_cli"]
            self.assertEqual(len(items), 1)
            self.assertIn("--bad-flag", items[0]["snippet"])
            self.assertIn("unrecognized arguments: --bad-flag", items[0]["error"])

    def test_audit_legacy_paths_detects_candidates_and_skips_urls_and_changelog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            _write(
                tmp_path,
                "docs/zh/dev.md",
                "Read `config/broker.yaml`, `adapters/benchmarks/x/data.py`, `corsi/orchestration/algorithms/gepa/`, "
                "and `agents/<role>`.\n"
                "URL: https://gitcode.com/Agent_RSI/CO-RSI/blob/abc/src/corsi/adapters/x.py\n",
            )
            _write(tmp_path, "CHANGELOG.md", "Migrated from `src/corsi/`.\n")

            proc = _run_audit(tmp_path, "--format", "json", "--only", "legacy_paths")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            items = json.loads(proc.stdout)["legacy_paths"]
            patterns = {item["pattern"] for item in items}
            self.assertIn("config/broker.yaml", patterns)
            self.assertIn("adapters/{benchmarks,workers,targets}/", patterns)
            self.assertIn("corsi/orchestration/{common,algorithms}/", patterns)
            self.assertIn("agents/<", patterns)
            self.assertNotIn("src/corsi/", patterns)
            self.assertFalse(any(item["location"].startswith("CHANGELOG.md") for item in items))

    def test_audit_text_output_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            _write(tmp_path, "docs/zh/guide.md", "Clean guide.\n")
            proc = _run_audit(tmp_path, "--format", "text")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("[env_vars]", proc.stdout)
            self.assertIn("[inline_cli]", proc.stdout)
            self.assertIn("[legacy_paths]", proc.stdout)
