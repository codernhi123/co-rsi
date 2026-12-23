# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded SkillOpt patches and protected slow guidance updates."""

import json

from corsi.algorithm.skillopt.config import PLAN
from corsi.algorithm.skillopt.prompt_templates import load as load_prompt
from corsi.algorithm.skillopt.shared import PatchError, patch_call, prompt, texts
from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.optimize import skill_patch
from corsi.orchestration.operator.shared.structured_prompt import invoke
from corsi.substrate.configuration import fields


class SkillOptOptimize(OptimizeOperator):
    implementation_dependencies = (load_prompt,)
    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True
    required_plan_format = PLAN

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    @staticmethod
    def optimize(candidate, diagnosis, ctx):
        data = skill_patch.document(diagnosis.summary)
        if data.get("schema") != PLAN:
            raise InvalidOperatorOutput("SkillOpt requires its reflection plan")
        config = ctx.inputs["skillopt"]
        files = texts({path: candidate.read_bytes(path) for path in candidate.list_paths()})
        if data.get("invalid_patch"):
            ctx.record("skillopt-patch", dict(edits=[], invalid_patch=data["invalid_patch"]))
            return
        if data["phase"] == "slow":
            after = dict(files)
            for path, content in data.get("guidance", {}).items():
                if path not in files or not isinstance(content, str):
                    raise InvalidOperatorOutput("Invalid SkillOpt slow guidance")
                if not content.strip() or "\0" in content:
                    raise InvalidOperatorOutput("Invalid SkillOpt slow guidance")
                if skill_patch.START in content or skill_patch.END in content:
                    raise InvalidOperatorOutput("Guidance cannot contain section markers")
                block = skill_patch.START + "\n" + content.strip() + "\n" + skill_patch.END
                old = skill_patch.section(files[path])
                separator = "\n" if files[path].endswith("\n") else "\n\n"
                after[path] = files[path].replace(old, block) if old else files[path] + separator + block + "\n"
        else:
            edits = []
            try:
                counter = 0

                def merge(group, source):
                    nonlocal counter
                    if len(group) < 2:
                        return group[0] if group else []
                    counter += 1
                    reply = invoke(
                        ctx,
                        f"skillopt-merge-{counter}",
                        prompt("merge_final" if source == "failure_first" else "merge_" + source),
                        dict(files=files, kind=source, patches=group, meta_skill=data.get("meta_skill", "")),
                    )
                    parsed = patch_call(skill_patch.parse, reply, source if source in ("failure", "success") else "")
                    body = skill_patch.document(reply)
                    body = body.get("patch", body)
                    return dict(edits=parsed, reasoning=body.get("reasoning", ""), merge_level=counter)

                merged = []
                for source in ("failure", "success"):
                    group = [patch if isinstance(patch, dict) else dict(edits=patch)
                             for patch in data["proposals"][source]]
                    while len(group) > 1:
                        width = config["merge_batch_size"]
                        group = [merge(group[i:i + width], source) for i in range(0, len(group), width)]
                    if group:
                        merged.append(group[0])
                consolidated = merge(merged, "failure_first")
                edits = consolidated["edits"] if consolidated else []
                if len(edits) > config["edit_budget"]:
                    reply = invoke(
                        ctx,
                        "skillopt-rank",
                        load_prompt("ranking"),
                        dict(files=files, edits=edits, budget=config["edit_budget"],
                             meta_skill=data.get("meta_skill", "")),
                    )
                    edits = [edits[i] for i in patch_call(skill_patch.ranked, reply, len(edits), config["edit_budget"])]
                edits = patch_call(skill_patch.parse, json.dumps(dict(edits=edits)))
                after = patch_call(skill_patch.apply, files, edits, config["edit_budget"])
                patch_call(lambda: {path: content.encode("utf-8") for path, content in after.items()})
                if any("\0" in content for content in after.values()):
                    raise PatchError("Skill text cannot contain NUL bytes")
                if any(candidate.access(path) != "editable" for path in after if after[path] != files.get(path)):
                    raise PatchError("Skill patch targets a non-editable path")
            except PatchError as exc:
                ctx.record("skillopt-patch", dict(edits=edits, invalid_patch=str(exc)))
                return
            ctx.record("skillopt-patch", dict(edits=edits))
        replacements = {path: content.encode("utf-8") for path, content in after.items() if content != files.get(path)}
        for path, content in replacements.items():
            candidate.write_bytes(path, content)
