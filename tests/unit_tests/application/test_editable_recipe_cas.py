# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for unfrozen recipe.yaml optimistic-lock CAS helpers."""

from __future__ import annotations

import pytest

from corsi.application.recipe import (
    RecipeHashConflictError,
    compute_recipe_sha256,
    read_editable_recipe,
    update_editable_recipe,
    verify_confirmed_recipe_hash,
)

_MINIMAL_WORKSPACE_YAML = """name: demo-cas
target:
  kind: workspace
  source: ./seed
loop:
  max_attempts: 1
"""


@pytest.mark.unit
def test_read_and_cas_patch_and_content_update(tmp_path):
    recipe_path = tmp_path / "recipe.yaml"
    recipe_path.write_text(_MINIMAL_WORKSPACE_YAML, encoding="utf-8")

    snap1 = read_editable_recipe(recipe_path)
    assert snap1.sha256 == compute_recipe_sha256(_MINIMAL_WORKSPACE_YAML)

    snap2 = update_editable_recipe(
        recipe_path,
        expected_sha256=snap1.sha256,
        patch={"loop": {"max_attempts": 3}},
        validate=False,
    )
    assert snap2.sha256 != snap1.sha256
    assert "max_attempts: 3" in recipe_path.read_text(encoding="utf-8")

    updated_text = snap2.content.replace("name: demo-cas", "name: demo-cas-v2")
    snap3 = update_editable_recipe(
        recipe_path,
        expected_sha256=snap2.sha256,
        content=updated_text,
        validate=False,
    )
    assert "name: demo-cas-v2" in snap3.content
    assert verify_confirmed_recipe_hash(recipe_path, snap3.sha256).sha256 == snap3.sha256


@pytest.mark.unit
def test_cas_stale_hash_raises_conflict_and_preserves_disk(tmp_path):
    recipe_path = tmp_path / "recipe.yaml"
    recipe_path.write_text(_MINIMAL_WORKSPACE_YAML, encoding="utf-8")
    snap1 = read_editable_recipe(recipe_path)

    user_edit = _MINIMAL_WORKSPACE_YAML.replace("max_attempts: 1", "max_attempts: 2")
    recipe_path.write_text(user_edit, encoding="utf-8")
    current_sha = compute_recipe_sha256(user_edit)

    with pytest.raises(RecipeHashConflictError) as exc_info:
        update_editable_recipe(
            recipe_path,
            expected_sha256=snap1.sha256,
            patch={"loop": {"max_attempts": 9}},
            validate=False,
        )
    assert exc_info.value.expected_sha256 == snap1.sha256
    assert exc_info.value.current_sha256 == current_sha
    assert recipe_path.read_text(encoding="utf-8") == user_edit

    with pytest.raises(RecipeHashConflictError):
        verify_confirmed_recipe_hash(recipe_path, snap1.sha256)


@pytest.mark.unit
def test_cas_rejects_literal_secret_and_invalid_yaml(tmp_path):
    recipe_path = tmp_path / "recipe.yaml"
    recipe_path.write_text(_MINIMAL_WORKSPACE_YAML, encoding="utf-8")
    snap = read_editable_recipe(recipe_path)

    with pytest.raises(ValueError, match="credential|secret|environment"):
        update_editable_recipe(
            recipe_path,
            expected_sha256=snap.sha256,
            patch={"api_key": "sk-literal-123"},
            validate=False,
        )
    assert recipe_path.read_text(encoding="utf-8") == _MINIMAL_WORKSPACE_YAML

    with pytest.raises(ValueError):
        update_editable_recipe(
            recipe_path,
            expected_sha256=snap.sha256,
            content="not: [valid: yaml",
            validate=False,
        )
    assert recipe_path.read_text(encoding="utf-8") == _MINIMAL_WORKSPACE_YAML
