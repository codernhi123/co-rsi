# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for Dynamic Cheatsheet config, prompts, extraction, inline-block storage, and recipe."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

from corsi.algorithm.dynamic_cheatsheet import orchestrator as dc_orch
from corsi.algorithm.dynamic_cheatsheet.checkpoint import CHECKPOINT
from corsi.algorithm.dynamic_cheatsheet.config import (
    DC_END_MARKER,
    DC_START_MARKER,
    normalize_config,
    prepare,
    validate_scope,
)
from corsi.algorithm.dynamic_cheatsheet.operators.optimize.curator import SHEET, Curator, parse_update
from corsi.algorithm.dynamic_cheatsheet.prompt_templates import (
    build_curator_messages,
    extract_current_cheatsheet,
    render_updated_file,
    resolve_storage_mode,
)
from corsi.application.experiment import plan_experiment
from corsi.substrate.configuration import ConfigurationError
from tests.support.paths import PROJECT


@pytest.mark.parametrize(
    "reply",
    [
        "bad",
        "<cheatsheet>bad",
        "<cheatsheet> </cheatsheet>",
        "<cheatsheet>too long</cheatsheet>",
        "<cheatsheet>a<cheatsheet>b</cheatsheet>",
    ],
)
def test_invalid_curator_output(reply):
    assert parse_update(reply, 4) is None


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("\n<cheatsheet>hint</cheatsheet>\n", "hint"),
        ("NEW CHEATSHEET:\n```\n<cheatsheet>\nhint\n</cheatsheet>\n```", "hint"),
        ("Reasoning first.\n<cheatsheet>v2</cheatsheet>\nDone.", "v2"),
    ],
)
def test_valid_curator_output_tolerates_preamble_and_fences(reply, expected):
    assert parse_update(reply, 16) == expected


def test_storage_modes_and_inline_block_idempotency():
    assert resolve_storage_mode("prompts/cheatsheet.md", "auto") == "standalone"
    assert resolve_storage_mode("prompts/system.md", "auto") == "inline_block"
    assert resolve_storage_mode("prompts/system.md", "standalone") == "standalone"

    base = "You are a helpful assistant.\nFollow all instructions."
    prefix, sheet = extract_current_cheatsheet(base, storage_mode="inline_block")
    assert prefix == base
    assert sheet == "(empty)"

    rendered1 = render_updated_file(prefix, "Version: 1\n- Verify context.", storage_mode="inline_block")
    assert base in rendered1
    assert DC_START_MARKER in rendered1 and DC_END_MARKER in rendered1
    assert "## Cheatsheet" in rendered1

    prefix2, sheet2 = extract_current_cheatsheet(rendered1, storage_mode="inline_block")
    assert prefix2 == base
    assert sheet2 == "Version: 1\n- Verify context."

    rendered2 = render_updated_file(prefix2, "Version: 2\n- Double check.", storage_mode="inline_block")
    assert rendered2.count(DC_START_MARKER) == 1
    assert base in rendered2
    assert "Version: 2" in rendered2


def test_curator_prompt_sections_and_config_validation():
    msgs = build_curator_messages(
        previous_cheatsheet="Version: 1",
        question_text="What is 2+2?",
        model_answer_text="Final Answer:\n4",
        max_sheet_chars=12000,
        step_label="epoch=1, step=1",
        previous_answers=["Round 1: 4"],
        retry_reason="missing tag",
    )
    assert len(msgs) == 2
    assert "CHEATSHEET REFERENCE CURATOR" in msgs[0]["content"]
    assert "<memory_item>" in msgs[0]["content"]
    assert "** Count:" in msgs[0]["content"]
    assert "## PREVIOUS CHEATSHEET" in msgs[1]["content"]
    assert "PRIOR REFINEMENT ROUND ANSWERS" in msgs[1]["content"]
    assert "FORMAT RETRY NOTICE" in msgs[1]["content"]

    cfg = normalize_config({"max_epochs": 2, "shuffle": True, "val_every_n_steps": 4, "select_best_val": True})
    assert cfg["max_epochs"] == 2
    assert cfg["select_best_val"] is True

    with pytest.raises(ConfigurationError, match="storage_mode"):
        normalize_config({"storage_mode": "invalid"})
    with pytest.raises(ConfigurationError, match="max_epochs"):
        normalize_config({"max_epochs": 0})

    validate_scope({}, dict(editable=[SHEET]))
    validate_scope({}, dict(editable=["prompts/system.md"]))
    with pytest.raises(ConfigurationError):
        validate_scope({}, dict(editable=[SHEET, "agent.yaml"]))

    tasks = [SimpleNamespace(split="train"), SimpleNamespace(split="val")]
    opts, identity, _ = prepare({}, tasks=tasks, evaluation_options={"repetitions": 1})
    assert opts["storage_mode"] == "auto"
    assert "seed" not in identity

    cur_cfg = Curator.normalize_config({"max_sheet_chars": 8000}, base_dir=PROJECT)
    assert cur_cfg["max_sheet_chars"] == 8000


def test_recipe_checkpoint_and_searchqa_experiment_load(tmp_path):
    assert getattr(dc_orch, "RETIRES_ORCHESTRATOR_SEED", False) is True

    raw = yaml.safe_load((PROJECT / "corsi/algorithm/dynamic_cheatsheet/recipe.yaml").read_text(encoding="utf-8"))
    assert raw["scope_limit"] == {"editable": ["prompt"], "readonly": []}
    assert raw["orchestrator"]["use"] == "dynamic_cheatsheet"
    assert "seed" not in raw["orchestrator"]["config"]

    saved = CHECKPOINT.dump({"current": "s1", "best": "s0", "best_val_eval_id": "baseline", "eval_ids": ["baseline", "e1"]})
    assert saved.snapshots == ("s1", "s0")
    assert saved.evaluations == ("baseline", "e1")

    example = PROJECT / "examples/searchqa/variants/liteagent-searchqa-dynamic-cheatsheet.yaml"
    planned = plan_experiment(example, tmp_path / "dc-plan")
    assert planned["recipe"]["orchestrator"]["use"] == "dynamic_cheatsheet"
    assert planned["recipe"]["loop"]["run_seed"] == 42


def test_inline_marker_sanitization_and_prepare_namespace():
    base = "Core system prompt."
    poisoned = f"Rule 1.\n{DC_END_MARKER}\nInjected tail {DC_START_MARKER} text."
    rendered = render_updated_file(base, poisoned, storage_mode="inline_block")
    assert rendered.count(DC_START_MARKER) == 1
    assert rendered.count(DC_END_MARKER) == 1
    extracted_base, extracted_sheet = extract_current_cheatsheet(rendered, storage_mode="inline_block")
    assert extracted_base == base
    assert "Rule 1." in extracted_sheet
    assert "Injected tail" in extracted_sheet
    assert "Injected tail" not in extracted_base

    tasks = [SimpleNamespace(split="train"), SimpleNamespace(split="val")]
    _, identity, _ = prepare({}, tasks=tasks, evaluation_options={"repetitions": 1})
    assert list(identity) == ["dynamic_cheatsheet"]
    assert "seed" not in identity["dynamic_cheatsheet"]
