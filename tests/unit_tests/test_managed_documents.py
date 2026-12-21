# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Check metadata and tracked references in the repository's development documents."""

import subprocess
import sys
from pathlib import Path

from tests.support.paths import git_executable


def test_managed_document_metadata_and_references():
    root = Path(__file__).resolve().parents[2]
    tracked = (
        subprocess.check_output([git_executable(), "ls-files", "-z", ".agents/agent-docs/*.md"], cwd=root)
        .decode()
        .split("\0")
    )
    documents = [arg for path in tracked if path for arg in ("--document", path)]
    validator = ".agents/skills/corsi-doc-writing/scripts/validate_document.py"
    subprocess.run([sys.executable, validator, "--current-schema", *documents], cwd=root, check=True)


def test_agent_lint_checks_pass():
    root = Path(__file__).resolve().parents[2]
    subprocess.run([sys.executable, "scripts/agent_lint/check.py"], cwd=root, check=True)


def test_developer_docs_pass_verification():
    root = Path(__file__).resolve().parents[2]
    subprocess.run([sys.executable, "scripts/verify_docs.py", "--check"], cwd=root, check=True)
