# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify unified CLI command tree (`init`, `harness`, `image`, help flags, and 4-step flow)."""

from __future__ import annotations

import json

import pytest

from corsi.cli import main as cli_main

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "argv",
    [
        ["--help"],
        ["doctor", "--help"],
        ["init", "--help"],
        ["plan", "--help"],
        ["evaluate", "--help"],
        ["run", "--help"],
        ["report", "--help"],
        ["example", "--help"],
        ["example", "list", "--help"],
        ["example", "show", "--help"],
        ["example", "fetch", "--help"],
        ["harness", "--help"],
        ["harness", "list", "--help"],
        ["harness", "setup", "--help"],
        ["image", "--help"],
        ["image", "list", "--help"],
        ["image", "build", "--help"],
        ["image", "prune", "--help"],
        ["agent", "--help"],
        ["checkpoint", "--help"],
        ["hotfix", "--help"],
        ["meta-agent", "--help"],
    ],
)
def test_every_cli_command_and_subcommand_provides_valid_help(argv, capsys):
    assert cli_main(argv) == 0
    captured = capsys.readouterr()
    assert captured.out.strip()


def test_experimental_commands_are_explicitly_labeled_in_help(capsys):
    assert cli_main(["--help"]) == 0
    root_help = capsys.readouterr().out
    assert "[Experimental]" in root_help

    for cmd in ("hotfix", "meta-agent"):
        assert cli_main([cmd, "--help"]) == 0
        assert "[Experimental]" in capsys.readouterr().out


def test_four_step_blank_directory_onboarding_with_init_and_plan(tmp_path, capsys):
    assert cli_main(["doctor", "--format", "json"]) == 0
    doctor_out = json.loads(capsys.readouterr().out)
    assert doctor_out["operation"] == "doctor"

    demo = tmp_path / "demo"
    assert cli_main(["init", "--dir", str(demo), "--format", "json"]) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["name"] == "demo"
    assert created["backend"] == "liteagent"
    assert set(created["files"]) == {".env.example", "README.md", "recipe.yaml"}
    assert (demo / "recipe.yaml").is_file()
    assert (demo / ".env.example").is_file()
    assert (demo / "README.md").is_file()

    assert cli_main(["plan", "--config", str(demo / "recipe.yaml"), "--format", "json"]) == 0
    planned = json.loads(capsys.readouterr().out)
    assert planned["status"] == "planned"
    assert planned["algorithm"]["preset"] == "gepa"

    # Reject passing both positional directory and --dir
    assert cli_main(["init", str(tmp_path / "a"), "--dir", str(tmp_path / "b"), "--format", "json"]) == 2
    capsys.readouterr()

    # Overwrite guard rejects non-empty directory unless --force is given
    assert cli_main(["init", "--dir", str(demo), "--format", "json"]) == 2
    capsys.readouterr()

    assert cli_main(["init", "--dir", str(demo), "--preset", "opro", "--force", "--format", "json"]) == 0
    updated = json.loads(capsys.readouterr().out)
    assert updated["preset"] == "opro"

    assert cli_main(["example", "list", "--format", "json"]) == 0
    listed_payload = json.loads(capsys.readouterr().out)
    assert listed_payload["count"] == 24
    assert len(listed_payload["examples"]) == 24
    assert all(item["distribution"] == "fetch" for item in listed_payload["examples"])


def test_harness_and_image_subcommands_return_structured_catalog_and_operations(monkeypatch, capsys):
    assert cli_main(["harness", "list", "--format", "json"]) == 0
    harnesses = json.loads(capsys.readouterr().out)
    by_name = {item["name"]: item for item in harnesses["harnesses"]}
    assert by_name["liteagent"]["maturity"] == "GA"
    assert by_name["jiuwenswarm"]["maturity"] == "GA"
    assert by_name["codex"]["maturity"] == "Experimental"

    monkeypatch.setattr(
        "corsi.substrate.container.list_local_images",
        lambda: [{"target": "liteagent", "maturity": "Optional", "aliases": ["corsi-liteagent:latest"], "installed": []}],
    )
    assert cli_main(["image", "list", "--format", "json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["count"] == 1
    assert listed["images"][0]["target"] == "liteagent"

    monkeypatch.setattr(
        "corsi.substrate.container.ensure_image",
        lambda target, *, platform, **_kwargs: {
            "image_id": "sha256:abc",
            "ref": f"corsi-runtime/{target}:deadbeef-{platform.replace('/', '-')}",
            "target": target,
            "platform": platform,
            "digest": "deadbeef",
            "cached": True,
        },
    )
    assert cli_main(["image", "build", "liteagent", "--platform", "linux/amd64", "--format", "json"]) == 0
    built = json.loads(capsys.readouterr().out)
    assert built["cached"] is True
    assert built["target"] == "liteagent"

    monkeypatch.setattr(
        "corsi.substrate.container.prune_unused_images",
        lambda *, dry_run=False: {"dry_run": dry_run, "candidates": ["corsi-runtime/framework:old"], "removed": []},
    )
    assert cli_main(["image", "prune", "--dry-run", "--format", "json"]) == 0
    pruned = json.loads(capsys.readouterr().out)
    assert pruned["dry_run"] is True
    assert pruned["candidates"] == ["corsi-runtime/framework:old"]
