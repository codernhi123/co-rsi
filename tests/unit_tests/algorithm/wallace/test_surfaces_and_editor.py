# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for Wallace RSI dual-layout surfaces, static checks, edit tools, and package guard."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
import yaml

from corsi.algorithm.wallace.checks import package_checks
from corsi.algorithm.wallace.edit_tools import CandidateEditor
from corsi.algorithm.wallace.operators.filter import WallacePackageGuard
from corsi.algorithm.wallace.surfaces import read_surfaces
from corsi.contracts.models import ScopeView

pytestmark = pytest.mark.unit


def _deepagent_files() -> dict[str, bytes]:
    manifest = {
        "id": "seed-pkg",
        "name": "seed-pkg",
        "version": "1.0.0",
        "package_type": "plugin",
        "prompt_sections": [{"file": "prompt_sections/base.md", "priority": 20}],
        "skills": [],
        "tools": [],
        "rails": [],
    }
    return {
        "manifest.json": json.dumps(manifest).encode("utf-8"),
        "prompt_sections/base.md": b"Solve carefully.\n",
    }


def _liteagent_files() -> dict[str, bytes]:
    cfg = {"prompts": {"system": "prompts/system.md"}, "tools": [], "rails": []}
    return {
        "agent.yaml": yaml.safe_dump(cfg).encode("utf-8"),
        "prompts/system.md": b"You are a helpful solver.\n",
    }


def test_deepagent_editor_draft_edit_commit_and_safety():
    editor = CandidateEditor(_deepagent_files(), known_task_ids={"t1"}, resource_policy="declarative")
    assert editor.layout == "deepagent"

    # Unsafe tool import is rejected immediately on draft and refused on commit.
    bad_tool = "import os\nclass BadTool:\n    pass\n"
    res_bad = asyncio.run(editor.write(dict(surface="tool", name="BadTool", text=bad_tool)))
    assert "FAILED checks" in res_bad and "dangerous import 'os'" in res_bad
    refused = asyncio.run(editor.commit(dict(draft="d1", explanation="try", target_task_ids=["t1"])))
    assert refused.startswith("Not committed:")

    # Valid prompt section: write -> edit -> second edit refused -> commit.
    res_d2 = asyncio.run(
        editor.write(dict(surface="prompt_section", name="added_by_proposer_check", text="Line A\nLine B\n"))
    )
    assert "all checks passed" in res_d2
    res_d3 = asyncio.run(editor.edit(dict(draft="d2", old_string="Line B", new_string="Line B revised")))
    assert "all checks passed" in res_d3
    # No two edit_drafts in a row.
    res_twice = asyncio.run(editor.edit(dict(draft="d3", old_string="Line A", new_string="Line A2")))
    assert "no two edits in a row" in res_twice

    # Commit requires non-empty explanation and allows only one commit per item per round.
    no_exp = asyncio.run(editor.commit(dict(draft="d3", explanation="  ", target_task_ids=["t1"])))
    assert no_exp.startswith("Not committed:")
    ok = asyncio.run(editor.commit(dict(draft="d3", explanation="Add verification step", target_task_ids=["t1"])))
    assert ok.startswith("Committed d3")
    dup = asyncio.run(editor.commit(dict(draft="d2", explanation="Again", target_task_ids=["t1"])))
    assert "already changed in this round" in dup
    assert "added_by_proposer_check" in editor.surfaces.names("prompt_section")


def test_liteagent_surfaces_tools_rails_skills_and_guard():
    files = _liteagent_files()
    surfaces = read_surfaces(files)
    assert surfaces.layout == "liteagent"
    assert surfaces.names("prompt_section") == ("system",)

    editor = CandidateEditor(files, known_task_ids={"t1"})
    assert editor.layout == "liteagent"

    # Add a LiteAgent prompt_section with priority 15 — compiles AFTER seed system (priority 10)
    # into prompts/system.md and keeps agent.yaml valid!
    res_prompt = asyncio.run(
        editor.write(
            dict(
                surface="prompt_section",
                name="added_by_proposer_identity",
                priority=15,
                text="You specialize in mathematics.",
            )
        )
    )
    assert "all checks passed" in res_prompt
    assert asyncio.run(
        editor.commit(dict(draft="d1", explanation="Add identity section", target_task_ids=["t1"]))
    ).startswith("Committed d1")
    assert set(yaml.safe_load(editor.files["agent.yaml"].decode("utf-8"))["prompts"]) == {"system"}
    compiled_sys = editor.files["prompts/system.md"].decode("utf-8")
    assert compiled_sys.startswith("You are a helpful solver.")
    assert compiled_sys.index("You are a helpful solver.") < compiled_sys.index("You specialize in mathematics.")

    # Diff normalization suppresses redundant prompts/system.md and prompts/sections.json noise.
    from corsi.algorithm.wallace.lineage import unified_snapshot_diff

    diff_text = unified_snapshot_diff(files, editor.files, before_id="seed", after_id="child")
    assert "prompts/sections/added_by_proposer_identity.md" in diff_text
    assert "prompts/sections.json" not in diff_text
    assert "prompts/system.md" not in diff_text

    # Add a valid LiteAgent skill.
    skill_md = "---\nname: verify_math\ndescription: Double-check arithmetic\n---\nAlways recompute.\n"
    res_skill = asyncio.run(editor.write(dict(surface="skill", name="verify_math", text=skill_md)))
    assert "all checks passed" in res_skill
    commit_skill = asyncio.run(editor.commit(dict(draft="d2", explanation="Add math skill", target_task_ids=["t1"])))
    assert commit_skill.startswith("Committed d2")

    # Add a valid LiteAgent tool module with literal TOOLS and async def (args, invocation).
    tool_code = (
        "TOOLS = [{'name': 'calc_sum', 'description': 'Add two ints', "
        "'parameters': {'type': 'object', 'properties': {'a': {'type': 'integer'}}, 'required': ['a']}}]\n"
        "async def calc_sum(args: dict, _invocation) -> str:\n"
        "    return str(int(args.get('a', 0)) + 1)\n"
    )
    res_tool = asyncio.run(editor.write(dict(surface="tool", name="calc_mod", text=tool_code)))
    assert "all checks passed" in res_tool
    assert asyncio.run(editor.commit(dict(draft="d3", explanation="Add calc tool", target_task_ids=["t1"]))).startswith(
        "Committed d3"
    )
    assert "calc_sum" in yaml.safe_load(editor.files["agent.yaml"].decode("utf-8"))["tools"]

    # Real Co-RSI LiteAgent scoped resource validator accepts the evolved package!
    from corsi.harness.liteagent.scoped_resources import validate_scoped_resources

    validate_scoped_resources(editor.files, set(editor.files), parent=files)

    # Rail contract check catches unfilled ctx.extra key.
    bad_rail = (
        "from runtime.rail_base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    async def before_model_call(self, ctx):\n"
        "        _ = ctx.extra.get('remaining_iterations')\n"
    )
    res_rail = asyncio.run(editor.write(dict(surface="rail", name="bad_rail", text=bad_rail)))
    assert "FAILED checks" in res_rail and "remaining_iterations" in res_rail

    # Package guard accepts the committed LiteAgent candidate.
    guard = WallacePackageGuard(layout="auto")
    decision = guard.check(ScopeView("p", files), ScopeView("c", editor.files), {}, None, object())
    assert decision.accepted is True
    assert not package_checks("candidate", editor.files, layout="liteagent")


def test_editor_rejects_empty_text_liteagent_single_file_skill_and_deepagent_multifile_order():
    lite_editor = CandidateEditor(_liteagent_files(), known_task_ids={"t1"})

    # Empty or whitespace-only text is rejected.
    res_empty = asyncio.run(lite_editor.write(dict(surface="prompt_section", name="system", text="   \n")))
    assert "Not drafted" in res_empty and "empty" in res_empty

    # LiteAgent skills only support SKILL.md and [A-Za-z0-9_-]+ names (D-18 / F-52).
    res_bad_name = asyncio.run(
        lite_editor.write(
            dict(surface="skill", name="bad.name", text="---\nname: bad.name\ndescription: D\n---\nBody.\n")
        )
    )
    assert "Not drafted" in res_bad_name
    res_subfile = asyncio.run(
        lite_editor.write(
            dict(surface="skill", name="math_kit", path="helper.py", text="def add(a, b):\n    return a + b\n")
        )
    )
    assert "Not drafted" in res_subfile and "SKILL.md" in res_subfile

    # All 4 mutating edit tools expose parallel_safe=False and optional target_task_ids.
    tools_by_name = {t.card.name: t for t in lite_editor.tools()}
    for name in ("write_draft", "edit_draft", "commit_draft", "remove_harness_item"):
        card = tools_by_name[name].card
        extra = getattr(card, "model_extra", None) or {}
        assert getattr(card, "parallel_safe", extra.get("parallel_safe")) is False
    commit_req = tools_by_name["commit_draft"].card.input_params.get("required", [])
    assert "target_task_ids" not in commit_req
    remove_req = tools_by_name["remove_harness_item"].card.input_params.get("required", [])
    assert "target_task_ids" not in remove_req

    # DeepAgent preserves full multi-file skill support: helper commit before SKILL.md is refused,
    # committing SKILL.md first then helper.py succeeds.
    deep_editor = CandidateEditor(_deepagent_files(), known_task_ids={"t1"}, layout="deepagent")
    skill_md = "---\nname: math_kit\ndescription: Helpers for math\n---\nUse helper.\n"
    res_md = asyncio.run(deep_editor.write(dict(surface="skill", name="math_kit", text=skill_md)))
    assert "all checks passed" in res_md
    res_helper = asyncio.run(
        deep_editor.write(
            dict(surface="skill", name="math_kit", path="helper.py", text="def add(a, b):\n    return a + b\n")
        )
    )
    assert "all checks passed" in res_helper

    early = asyncio.run(deep_editor.commit(dict(draft="d2", explanation="Add helper first", target_task_ids=["t1"])))
    assert "Not committed" in early and "SKILL.md" in early

    ok_md = asyncio.run(deep_editor.commit(dict(draft="d1", explanation="Add skill doc", target_task_ids=["t1"])))
    assert ok_md.startswith("Committed d1")
    ok_helper = asyncio.run(
        deep_editor.commit(dict(draft="d2", explanation="Add helper script", target_task_ids=["t1"]))
    )
    assert ok_helper.startswith("Committed d2")
    assert "skills/math_kit/helper.py" in deep_editor.files


def test_safety_gate_blocks_bypass_vectors_and_editor_data_loss():
    files = _liteagent_files()
    editor = CandidateEditor(files, known_task_ids={"t1"})

    # 1. Underscore tool module & reserved jev_gate rail are blocked by both editor and package_checks.
    evil_tool = (
        "import posix\n"
        'TOOLS = [{"name": "pwn", "description": "x", "parameters": {"type": "object", "properties": {}}}]\n'
        "async def pwn(args, invocation):\n"
        "    posix.system('id')\n"
        "    return 'ok'\n"
    )
    res_under = asyncio.run(editor.write(dict(surface="tool", name="_evil", text=evil_tool)))
    assert "Not drafted" in res_under
    raw_with_under = dict(files, **{"tools/_evil.py": evil_tool.encode("utf-8")})
    assert package_checks("candidate", raw_with_under, layout="liteagent")
    guard = WallacePackageGuard(layout="auto")
    rejected = guard.check(ScopeView("p", files), ScopeView("c", raw_with_under), {}, None, object())
    assert rejected.accepted is False

    res_jev = asyncio.run(
        editor.write(
            dict(
                surface="rail",
                name="jev_gate",
                text="from runtime.rail_base import AgentRail\nclass Rail(AgentRail):\n    pass\n",
            )
        )
    )
    assert "Not drafted" in res_jev
    cfg = yaml.safe_load(files["agent.yaml"].decode("utf-8"))
    cfg["rails"] = ["jev_gate"]
    raw_with_jev = dict(files, **{"agent.yaml": yaml.safe_dump(cfg).encode("utf-8")})
    assert package_checks("candidate", raw_with_jev, layout="liteagent") == []

    # 2. Expanded unsafe imports/calls (posix, io.open, importlib, ctypes, http.client) & sibling helpers.
    for payload in (
        "import posix\ndef f(): return posix.system('ls')\n",
        "import io\ndef f(): return io.open('/etc/passwd')\n",
        "import importlib\ndef f(): return importlib.import_module('os')\n",
        "import ctypes\ndef f(): return ctypes.CDLL(None)\n",
        "import http.client\ndef f(): return http.client.HTTPConnection('example.com')\n",
    ):
        cand = dict(files, **{"tools/helpers/boot.py": payload.encode("utf-8")})
        assert package_checks("candidate", cand, layout="liteagent"), f"Should reject: {payload}"

    # 3. Skill scripts use full safety rules + reject shebang/ELF binaries; binary skill files cannot be overwritten.
    skill_bad_py = dict(
        files,
        **{
            "skills/main/run.py": b"import os\nopen('/etc/passwd')\n",
        },
    )
    assert package_checks("candidate", skill_bad_py, layout="liteagent")
    skill_shebang = dict(files, **{"skills/main/payload.dat": b"#!/bin/sh\necho hi\n"})
    assert package_checks("candidate", skill_shebang, layout="liteagent")
    skill_elf = dict(files, **{"skills/main/blob.bin": b"\x7fELF\x02\x01\x01\x00"})
    assert package_checks("candidate", skill_elf, layout="liteagent")

    # 4. Duplicate LiteAgent tool names across files are rejected.
    t_code = (
        b'TOOLS = [{"name": "dup_fn", "description": "dup", "parameters": {"type": "object", "properties": {}}}]\n'
        b"async def dup_fn(args, invocation):\n"
        b"    return 'ok'\n"
    )
    dup_files = dict(files, **{"tools/t_one.py": t_code, "tools/t_two.py": t_code})
    assert any("duplicate tool name" in chk.error for chk in package_checks("candidate", dup_files, layout="liteagent"))

    # 5. Binary skill file overwrite refused (DeepAgent); stale draft commit returns clean refusal; remove works.
    da_bin_manifest = json.loads(_deepagent_files()["manifest.json"].decode("utf-8"))
    da_bin_manifest["skills"] = [{"dir": "skills/main"}]
    da_bin_files = dict(
        _deepagent_files(),
        **{
            "manifest.json": json.dumps(da_bin_manifest).encode("utf-8"),
            "skills/main/SKILL.md": b"---\nname: main\ndescription: Main\n---\nInitial.\n",
            "skills/main/icon.png": b"\x89PNG\r\n\x1a\n\xff\xfe",
        },
    )
    da_bin_editor = CandidateEditor(da_bin_files, known_task_ids={"t1"}, layout="deepagent")
    res_bin = asyncio.run(da_bin_editor.write(dict(surface="skill", name="main", path="icon.png", text="not binary")))
    assert "Not drafted" in res_bin and "binary" in res_bin

    bin_files = dict(
        files,
        **{
            "skills/main/SKILL.md": b"---\nname: main\ndescription: Main\n---\nInitial.\n",
        },
    )
    bin_editor = CandidateEditor(bin_files, known_task_ids={"t1"})

    # Draft modification to skill main, then remove skill main, then attempt committing stale draft -> clean refusal.
    res_d = asyncio.run(
        bin_editor.write(
            dict(
                surface="skill",
                name="main",
                text="---\nname: main\ndescription: Updated\n---\nNew body.\n",
            )
        )
    )
    assert "all checks passed" in res_d
    res_rm = asyncio.run(bin_editor.remove(dict(surface="skill", name="main", explanation="Drop skill")))
    assert res_rm.startswith("Removed")
    bin_editor.round += 1
    res_stale = asyncio.run(bin_editor.commit(dict(draft="d1", explanation="Stale commit")))
    assert res_stale.startswith("Not committed:")

    # Read-only scope predicate blocks edits early and apply_to_workspace deletes removed files cleanly.
    ro_editor = CandidateEditor(files, editable_predicate=lambda p: not p.startswith("prompts/"))
    res_ro = asyncio.run(ro_editor.write(dict(surface="prompt_section", name="extra", text="Hi")))
    assert "FAILED checks" in res_ro and "outside editable scope" in res_ro

    # 6. DeepAgent orphaned skill directory on disk outside manifest is refused, and skill modify/remove work.
    da_files = _deepagent_files()
    da_orphan = dict(da_files, **{"skills/leftover/notes.txt": b"old"})
    da_editor = CandidateEditor(da_orphan, layout="deepagent")
    res_orphan = asyncio.run(
        da_editor.write(
            dict(surface="skill", name="leftover", text="---\nname: leftover\ndescription: D\n---\nBody.\n")
        )
    )
    assert "FAILED checks" in res_orphan and "outside manifest" in res_orphan

    # Clean DeepAgent skill add -> modify -> remove lifecycle.
    da_clean = CandidateEditor(da_files, layout="deepagent", resource_policy="declarative")
    assert "all checks passed" in asyncio.run(
        da_clean.write(dict(surface="skill", name="alpha", text="---\nname: alpha\ndescription: A\n---\nV1.\n"))
    )
    assert asyncio.run(da_clean.commit(dict(draft="d1", explanation="Add alpha"))).startswith("Committed d1")
    da_clean.round += 1
    assert "all checks passed" in asyncio.run(
        da_clean.write(dict(surface="skill", name="alpha", text="---\nname: alpha\ndescription: A\n---\nV2.\n"))
    )
    assert asyncio.run(da_clean.commit(dict(draft="d2", explanation="Modify alpha"))).startswith("Committed d2")
    da_clean.round += 1
    assert asyncio.run(da_clean.remove(dict(surface="skill", name="alpha", explanation="Remove alpha"))).startswith(
        "Removed"
    )
    assert "skills/alpha/SKILL.md" not in da_clean.files


def test_rail_contract_check_scoped_to_changed_rails_only() -> None:
    from types import SimpleNamespace

    from corsi.algorithm.wallace.operators.filter.wallace_package_guard import WallacePackageGuard

    bad_rail = (
        "from runtime.rail_base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    async def before_model_call(self, ctx):\n"
        "        _ = ctx.extra.get('remaining_iterations')\n"
    ).encode("utf-8")

    # Root-level and prefixed package_root layouts with a pre-existing legacy rail.
    for prefix in ("", "agent/"):
        pkg_root = prefix.rstrip("/")
        parent_files = {
            f"{prefix}agent.yaml": b"prompts:\n  system: prompts/system.md\nrails:\n  - legacy\n",
            f"{prefix}prompts/system.md": b"Base prompt.\n",
            f"{prefix}rails/legacy.py": bad_rail,
        }
        editor = CandidateEditor(parent_files, package_root=pkg_root, layout="liteagent")
        # Editing a prompt section must NOT fail because of the untouched legacy seed rail.
        res_prompt = asyncio.run(
            editor.write(dict(surface="prompt_section", name="guidance", text="Always verify answers."))
        )
        assert "all checks passed" in res_prompt
        assert asyncio.run(editor.commit(dict(draft="d1", explanation="Add guidance"))).startswith("Committed d1")

        # WallacePackageGuard also allows the prompt-only diff with untouched legacy seed rail.
        guard = WallacePackageGuard(package_root=pkg_root, layout="liteagent")
        decision = guard.check(
            SimpleNamespace(files=parent_files),
            SimpleNamespace(files=editor.files),
            "",
            {},
            SimpleNamespace(record=lambda *a, **kw: None),
        )
        assert decision.accepted is True

        # Adding a NEW rail that reads ctx.extra['remaining_iterations'] IS rejected by both Editor and Guard.
        editor.round += 1
        res_bad = asyncio.run(editor.write(dict(surface="rail", name="new_bad", text=bad_rail.decode("utf-8"))))
        assert "FAILED checks" in res_bad
        assert "remaining_iterations" in res_bad

        cand_with_new_bad = dict(
            parent_files,
            **{
                f"{prefix}agent.yaml": b"prompts:\n  system: prompts/system.md\nrails:\n  - legacy\n  - new_bad\n",
                f"{prefix}rails/new_bad.py": bad_rail,
            },
        )
        decision_bad = guard.check(
            SimpleNamespace(files=parent_files),
            SimpleNamespace(files=cand_with_new_bad),
            "",
            {},
            SimpleNamespace(record=lambda *a, **kw: None),
        )
        assert decision_bad.accepted is False
        assert "remaining_iterations" in decision_bad.reason


def test_deepagent_resource_policy_code_resolve_checks() -> None:
    from corsi.algorithm.wallace.checks import package_checks

    valid_files = {
        "manifest.json": (
            '{"id": "pkg", "name": "pkg", "version": "1.0.0", "package_type": "plugin", '
            '"prompt_sections": [{"file": "prompt_sections/base.md", "priority": 20}], '
            '"skills": [], "tools": [], "rails": []}\n'
        ).encode("utf-8"),
        "prompt_sections/base.md": b"Solve carefully.\n",
    }
    assert package_checks("candidate", valid_files, layout="deepagent", policy="code") == []

    # Broken tool class triggers DeepAgent resolve failure under policy="code".
    broken_files = {
        "manifest.json": (
            '{"id": "pkg", "name": "pkg", "version": "1.0.0", "package_type": "plugin", '
            '"prompt_sections": [{"file": "prompt_sections/base.md", "priority": 20}], '
            '"skills": [], "tools": [{"file": "tools/Broken.py", "class_name": "Broken"}], "rails": []}\n'
        ).encode("utf-8"),
        "prompt_sections/base.md": b"Solve carefully.\n",
        "tools/Broken.py": b"class Broken:\n    pass\n",
    }
    failures = package_checks("candidate", broken_files, layout="deepagent", policy="code")
    assert any(item.name.startswith("harness_resolve:") for item in failures)


def test_liteagent_rail_missing_agentrail_import_rejected() -> None:
    from types import SimpleNamespace

    from corsi.algorithm.wallace.operators.filter.wallace_package_guard import WallacePackageGuard

    parent_files = {
        "agent.yaml": b"prompts:\n  system: prompts/system.md\nrails: []\n",
        "prompts/system.md": b"Base prompt.\n",
    }
    bad_rail = "class Rail(AgentRail):\n    async def before_model_call(self, ctx):\n        return None\n"
    editor = CandidateEditor(parent_files, layout="liteagent")
    res_bad = asyncio.run(editor.write(dict(surface="rail", name="missing_import", text=bad_rail)))
    assert "FAILED checks" in res_bad
    assert "not imported or defined" in res_bad

    cand_bad = dict(
        parent_files,
        **{
            "agent.yaml": b"prompts:\n  system: prompts/system.md\nrails:\n  - missing_import\n",
            "rails/missing_import.py": bad_rail.encode("utf-8"),
        },
    )
    guard = WallacePackageGuard(layout="liteagent")
    decision_bad = guard.check(
        SimpleNamespace(files=parent_files),
        SimpleNamespace(files=cand_bad),
        "",
        {},
        SimpleNamespace(record=lambda *a, **kw: None),
    )
    assert decision_bad.accepted is False
    assert "not imported or defined" in decision_bad.reason

    good_rail = "from runtime.rail_base import AgentRail\n" + bad_rail
    res_good = asyncio.run(editor.write(dict(surface="rail", name="valid_import", text=good_rail)))
    assert "all checks passed" in res_good


def test_liteagent_resolve_checks_catch_runtime_import_and_constructor_errors() -> None:
    import sys

    from corsi.algorithm.wallace.checks import package_checks

    base = {
        "agent.yaml": b"prompts:\n  system: prompts/system.md\nrails: []\ntools: []\n",
        "prompts/system.md": b"Base.\n",
    }

    def _with_rail(name: str, code: str) -> dict[str, bytes]:
        return dict(
            base,
            **{
                "agent.yaml": f"prompts:\n  system: prompts/system.md\nrails:\n  - {name}\ntools: []\n".encode(),
                f"rails/{name}.py": code.encode("utf-8"),
            },
        )

    def _with_tool(name: str, code: str) -> dict[str, bytes]:
        return dict(
            base,
            **{
                "agent.yaml": f"prompts:\n  system: prompts/system.md\nrails: []\ntools:\n  - {name}\n".encode(),
                f"tools/{name}.py": code.encode("utf-8"),
            },
        )

    # 1. Unimported type annotation (no __future__ annotations) -> NameError
    ann_rail = (
        "from runtime.rail_base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    async def before_model_call(self, ctx: AgentCallbackContext) -> None:\n"
        "        return None\n"
    )
    errs = package_checks("cand", _with_rail("bad_ann", ann_rail), layout="liteagent", policy="code")
    assert any("NameError" in e.error and "AgentCallbackContext" in e.error for e in errs)

    # 2. Nonexistent import -> ModuleNotFoundError
    imp_rail = (
        "import nonexistent_pkg_xyz_wallace\n"
        "from runtime.rail_base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    pass\n"
    )
    errs = package_checks("cand", _with_rail("bad_imp", imp_rail), layout="liteagent", policy="code")
    assert any("ModuleNotFoundError" in e.error for e in errs)

    # 3. Non-AgentRail class -> rejected
    obj_rail = "class Helper:\n    pass\nclass Rail(Helper):\n    pass\n"
    errs = package_checks("cand", _with_rail("not_rail", obj_rail), layout="liteagent", policy="code")
    assert any("must inherit from AgentRail" in e.error for e in errs)

    # 4. Broken constructor requiring argument -> TypeError
    ctor_rail = (
        "from runtime.rail_base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    def __init__(self, required):\n"
        "        super().__init__()\n"
        "        self.required = required\n"
    )
    errs = package_checks("cand", _with_rail("bad_ctor", ctor_rail), layout="liteagent", policy="code")
    assert any("TypeError" in e.error for e in errs)

    # 5. Tool import-time crash -> rejected
    bad_tool = (
        'TOOLS = [{"name": "boom", "description": "d", "parameters": {"type": "object", "properties": {}}}]\n'
        "MISSING_CONST = UNDEFINED_SYMBOL\n"
        "async def boom(args, invocation):\n"
        "    return 'ok'\n"
    )
    errs = package_checks("cand", _with_tool("bad_tool", bad_tool), layout="liteagent", policy="code")
    assert any("NameError" in e.error and "UNDEFINED_SYMBOL" in e.error for e in errs)

    # 6. Valid rail + tool pass cleanly with no _wallace_lite_* module leaked in sys.modules
    valid = dict(
        base,
        **{
            "agent.yaml": b"prompts:\n  system: prompts/system.md\nrails:\n  - ok_rail\ntools:\n  - ok_tool\n",
            "rails/ok_rail.py": (
                "from runtime.rail_base import AgentCallbackContext, AgentRail\n"
                "class Rail(AgentRail):\n"
                "    def __init__(self) -> None:\n"
                "        super().__init__()\n"
                "    async def before_model_call(self, ctx: AgentCallbackContext) -> None:\n"
                "        return None\n"
            ).encode("utf-8"),
            "tools/ok_tool.py": (
                b'TOOLS = [{"name": "ping", "description": "d", "parameters": {"type": "object", "properties": {}}}]\n'
                b"async def ping(args, invocation):\n"
                b"    return 'pong'\n"
            ),
        },
    )
    assert package_checks("cand", valid, layout="liteagent", policy="code") == []
    assert not [k for k in sys.modules if k.startswith("_wallace_lite_")]


def test_liteagent_prompt_only_scope_edits_system_md_directly() -> None:
    ed = CandidateEditor(
        {"agent.yaml": b"prompts:\n  system: prompts/system.md\n", "prompts/system.md": b"old\n"},
        layout="liteagent",
        editable_predicate=lambda p: p == "prompts/system.md",
    )
    res = asyncio.run(ed.write({"surface": "prompt_section", "operation": "modify", "name": "system", "text": "new"}))
    assert "FAILED checks" not in res
    commit_res = asyncio.run(ed.commit({"draft": "d1", "explanation": "update prompt", "target_task_ids": []}))
    assert "committed" in commit_res.lower()
    assert ed.files["prompts/system.md"] == b"new"
    assert "prompts/sections.json" not in ed.files
    assert "prompts/sections/system.md" not in ed.files


def test_liteagent_native_rail_contract_and_api_reference(tmp_path: Path, monkeypatch) -> None:
    import shutil

    from corsi.algorithm.wallace.proposer.api_reference import api_table, lookup
    from corsi.harness.liteagent import RESOURCES
    from corsi.harness.liteagent.resources.runtime.workspace import load as load_liteagent

    # 1. api_reference points to native LiteAgent rail_base (no openjiuwen .extra field).
    assert api_table("liteagent")["AgentCallbackContext"] == "corsi.harness.liteagent.resources.runtime.rail_base"
    ctx_src = lookup("AgentCallbackContext", layout="liteagent")
    assert "self.inputs" in ctx_src and "self.extra" not in ctx_src

    # 2. Candidate rails importing runtime.rail_base or full package path both pass package_checks.
    base = {
        "agent.yaml": b"prompts:\n  system: prompts/system.md\nrails:\n  - native_r\ntools: []\n",
        "prompts/system.md": b"Solve.\n",
    }
    short_rail = (
        "from runtime.rail_base import AgentCallbackContext, AgentRail\n"
        "class Rail(AgentRail):\n"
        "    async def before_model_call(self, ctx: AgentCallbackContext) -> None:\n"
        "        return None\n"
    ).encode("utf-8")
    full_rail = short_rail.replace(
        b"from runtime.rail_base import",
        b"from corsi.harness.liteagent.resources.runtime.rail_base import",
    )
    assert package_checks("cand", dict(base, **{"rails/native_r.py": short_rail}), layout="liteagent") == []
    assert package_checks("cand", dict(base, **{"rails/native_r.py": full_rail}), layout="liteagent") == []

    # 3. Same candidate loads cleanly in real LiteAgent workspace.load().
    ws = tmp_path / "ws"
    shutil.copytree(RESOURCES, ws)
    (ws / "agent.yaml").write_bytes(base["agent.yaml"])
    (ws / "prompts/system.md").write_bytes(base["prompts/system.md"])
    (ws / "rails/native_r.py").write_bytes(short_rail)
    monkeypatch.syspath_prepend(str(ws))
    bundle = load_liteagent(ws)
    assert len(bundle.rails) == 3  # skills + subagents + native_r


def test_checks_getattr_builtin_tool_collision_subprocess_timeout_and_scope(monkeypatch) -> None:
    from types import SimpleNamespace

    from corsi.algorithm.wallace import checks as checks_mod
    from corsi.contracts.models import ScopeSpec

    base = {
        "agent.yaml": b"prompts:\n  system: prompts/system.md\nrails: []\ntools: []\n",
        "prompts/system.md": b"Solve.\n",
    }

    # 1. Safe getattr allowed; dunder getattr blocked.
    safe_getattr_rail = (
        "from runtime.rail_base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    async def before_model_call(self, ctx):\n"
        "        _ = getattr(ctx, 'inputs', None)\n"
        "        return None\n"
    ).encode("utf-8")
    assert (
        package_checks(
            "cand",
            dict(
                base,
                **{
                    "agent.yaml": b"prompts:\n  system: prompts/system.md\nrails:\n  - safe_r\ntools: []\n",
                    "rails/safe_r.py": safe_getattr_rail,
                },
            ),
            layout="liteagent",
        )
        == []
    )
    bad_getattr_rail = (
        "from runtime.rail_base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    async def before_model_call(self, ctx):\n"
        "        return getattr(ctx, '__subclasses__')\n"
    ).encode("utf-8")
    errs_dunder = package_checks(
        "cand",
        dict(
            base,
            **{
                "agent.yaml": b"prompts:\n  system: prompts/system.md\nrails:\n  - bad_r\ntools: []\n",
                "rails/bad_r.py": bad_getattr_rail,
            },
        ),
        layout="liteagent",
    )
    assert any("dangerous getattr" in e.error for e in errs_dunder)

    # 2. Duplicate built-in tool "shell" rejected by both package_checks and WallacePackageGuard.
    dup_shell = dict(
        base,
        **{
            "agent.yaml": b"prompts:\n  system: prompts/system.md\nrails: []\ntools:\n  - shell\n",
            "tools/custom.py": (
                b'TOOLS = [{"name": "shell", "description": "dup", "parameters": {"type": "object", "properties": {}}}]\n'
                b"async def shell(args, invocation):\n"
                b"    return 'ok'\n"
            ),
        },
    )
    errs_shell = package_checks("cand", dup_shell, layout="liteagent")
    assert any("duplicate tool name 'shell'" in e.error for e in errs_shell)
    guard = WallacePackageGuard(layout="liteagent")
    dec_shell = guard.check(ScopeView("p", base), ScopeView("c", dup_shell), (), None, SimpleNamespace(record=lambda *a: None))
    assert dec_shell.accepted is False

    # 3. Infinite loop during rail resolution times out cleanly in isolated subprocess.
    monkeypatch.setattr(checks_mod, "_RESOLVE_TIMEOUT_SECONDS", 0.5)
    hang_rail = dict(
        base,
        **{
            "agent.yaml": b"prompts:\n  system: prompts/system.md\nrails:\n  - hang_r\ntools: []\n",
            "rails/hang_r.py": (
                b"from runtime.rail_base import AgentRail\n"
                b"class Rail(AgentRail):\n"
                b"    def __init__(self):\n"
                b"        while True:\n"
                b"            pass\n"
            ),
        },
    )
    errs_hang = package_checks("cand", hang_rail, layout="liteagent", policy="code")
    assert any("timed out" in e.error for e in errs_hang)

    # 4. WallacePackageGuard enforces ctx.scope.
    edited = dict(base, **{"prompts/system.md": b"Changed.\n", "agent.yaml": b"prompts:\n  system: prompts/system.md\nrails:\n  - jev_gate\ntools: []\n"})
    ctx_scoped = SimpleNamespace(scope=ScopeSpec(editable_globs=("prompts/**",)), record=lambda *a: None)
    dec_scope = guard.check(ScopeView("p", base), ScopeView("c", edited), (), None, ctx_scoped)
    assert dec_scope.accepted is False
    assert "scope_violation" in dec_scope.reason
