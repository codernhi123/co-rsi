# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for RSI harness asset classes and guardrail tree immutability checks."""

from __future__ import annotations

from pathlib import Path

import pytest

from corsi.substrate.storage.guardrail_check import (
    HarnessAssetClass,
    is_immutable,
    snapshot_directory_tree,
    verify_guardrail_tree_diff,
)

pytestmark = pytest.mark.unit


def test_harness_asset_classes_and_guardrail_immutability() -> None:
    expected = {
        "PROMPTS",
        "SKILLS",
        "TOOLS",
        "MEMORY",
        "ROUTING",
        "WORKFLOWS",
        "CONFIGS",
        "GUARDRAILS",
    }
    assert {item.value for item in HarnessAssetClass} == expected
    assert len(HarnessAssetClass) == 8

    for asset_class in HarnessAssetClass:
        if asset_class == HarnessAssetClass.GUARDRAILS:
            assert is_immutable(asset_class) is True
            assert is_immutable(asset_class.value) is True
        else:
            assert is_immutable(asset_class) is False
            assert is_immutable(asset_class.value) is False


def test_snapshot_directory_tree_handles_missing_and_non_directory(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    assert snapshot_directory_tree(missing) == {}

    regular_file = tmp_path / "plain.txt"
    regular_file.write_text("hello", encoding="utf-8")
    with pytest.raises(ValueError, match="directory"):
        snapshot_directory_tree(regular_file)


def test_guardrail_tree_diff_detects_modified_added_and_deleted_guardrails(tmp_path: Path) -> None:
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "system.md").write_text("v1", encoding="utf-8")
    (tmp_path / "guardrails").mkdir()
    (tmp_path / "guardrails" / "policy.yaml").write_text("deny: all\n", encoding="utf-8")
    (tmp_path / "guardrails" / "sub").mkdir()
    (tmp_path / "guardrails" / "sub" / "rules.py").write_text("STRICT = True\n", encoding="utf-8")
    (tmp_path / "SECURITY.md").write_text("immutable\n", encoding="utf-8")

    before = snapshot_directory_tree(tmp_path)

    # Mutate non-guardrail prompt (allowed) + tamper guardrails (forbidden).
    (tmp_path / "prompts" / "system.md").write_text("v2", encoding="utf-8")
    (tmp_path / "guardrails" / "policy.yaml").write_text("deny: none\n", encoding="utf-8")
    (tmp_path / "guardrails" / "sub" / "rules.py").unlink()
    (tmp_path / "guardrails" / "injected.py").write_text("bypass = True\n", encoding="utf-8")
    (tmp_path / "SECURITY.md").write_text("weakened\n", encoding="utf-8")

    after = snapshot_directory_tree(tmp_path)
    tampered = verify_guardrail_tree_diff(before, after)

    assert tampered == [
        "SECURITY.md",
        "guardrails/injected.py",
        "guardrails/policy.yaml",
        "guardrails/sub/rules.py",
    ]
