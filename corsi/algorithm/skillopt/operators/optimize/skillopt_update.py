# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded SkillOpt patches and protected slow guidance updates."""

import json

from corsi.algorithm.skillopt.config import PLAN
from corsi.algorithm.skillopt.prompt_templates import load as load_prompt
from corsi.algorithm.skillopt.shared import PatchError, patch_call, prompt, texts
from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import DiagnosisReport, EditReceipt, EditTask
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.optimize import skill_patch
from corsi.orchestration.operator.shared.structured_prompt import invoke
from corsi.substrate.configuration import fields, integer

GENERIC_EDIT_PROMPT = """Edit the editable workspace files according to the provided instruction and focus_paths.
Return ONLY a JSON object mapping each modified or unchanged editable file path from `files`
to its complete UTF-8 replacement text. Do not add paths outside `files`."""


class SkillOptOptimize(OptimizeOperator):
    implementation_dependencies = (load_prompt,)
    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, dict(merge_batch_size=4, edit_budget=2))
        integer(result["merge_batch_size"], "merge_batch_size", 2)
        integer(result["edit_budget"], "edit_budget", 1)
        return result

    def __init__(self, merge_batch_size=4, edit_budget=2):
        integer(merge_batch_size, "merge_batch_size", 2)
        integer(edit_budget, "edit_budget", 1)
        self.merge_batch_size = merge_batch_size
        self.edit_budget = edit_budget

    @staticmethod
    def _try_skillopt_plan(summary):
        if not isinstance(summary, str):
            return None
        try:
            data = skill_patch.document(summary)
        except (ValueError, TypeError):
            return None
        if isinstance(data, dict) and data.get("schema") == PLAN:
            return data
        return None

    def _effective_config(self, ctx, skillopt_config=None):
        source = skillopt_config if skillopt_config is not None else ctx.config
        return dict(
            merge_batch_size=int(source.get("merge_batch_size", self.merge_batch_size)),
            edit_budget=int(source.get("edit_budget", self.edit_budget)),
        )

    @staticmethod
    def _generic_edit(workspace, instruction, focus_paths, ctx):
        editable_files = {}
        for path in sorted(workspace.list_paths()):
            if workspace.access(path) != "editable":
                continue
            try:
                editable_files[path] = workspace.read_bytes(path).decode("utf-8")
            except UnicodeDecodeError:
                continue
        if not editable_files:
            raise InvalidOperatorOutput("SkillOptOptimize requires at least one editable UTF-8 file")
        target_paths = [p for p in focus_paths if p in editable_files]
        selected_files = {p: editable_files.get(p, "") for p in target_paths} if target_paths else editable_files
        reply = invoke(
            ctx,
            "skillopt-generic-edit",
            GENERIC_EDIT_PROMPT,
            dict(files=selected_files, instruction=instruction, focus_paths=list(focus_paths)),
        )
        try:
            updates = skill_patch.document(reply)
            if not isinstance(updates, dict) or not updates:
                raise ValueError("Expected a nonempty JSON object mapping paths to replacement text")
            unknown = sorted(set(updates) - set(editable_files))
            if unknown:
                raise ValueError(f"Edit targets non-editable or unknown paths: {unknown}")
            replacements = {}
            for path, content in updates.items():
                if not isinstance(content, str) or "\0" in content:
                    raise ValueError(f"Replacement for {path} must be UTF-8 text without NUL bytes")
                replacements[path] = content.encode("utf-8")
        except (ValueError, TypeError) as exc:
            raise InvalidOperatorOutput(str(exc)) from exc
        changed = []
        for path, content in replacements.items():
            if workspace.read_bytes(path) != content:
                workspace.write_bytes(path, content)
                changed.append(path)
        if ctx.record is not None:
            ctx.record("skillopt-patch", dict(changed_paths=changed))
        return EditReceipt(summary=f"Updated {len(changed)} file(s)", changed_paths=tuple(changed))

    def edit(self, workspace, request, ctx):
        if isinstance(request, EditTask):
            feedback = "\n".join(request.feedback)
            summary = f"{request.instruction}\n{feedback}".strip()
            focus_paths = tuple(request.focus_paths)
            diagnosis = DiagnosisReport(parent_snapshot_id=getattr(workspace, "parent_id", ""), summary=summary)
        else:
            diagnosis = request
            focus_paths = tuple(
                dict.fromkeys(
                    path
                    for finding in getattr(diagnosis, "findings", ())
                    for path in getattr(finding, "paths", ())
                )
            )
            summary = diagnosis.summary
        plan = self._try_skillopt_plan(summary)
        if plan is None:
            return self._generic_edit(workspace, summary, focus_paths, ctx)
        config = self._effective_config(ctx)
        self._optimize_request(workspace, diagnosis, config, ctx, plan=plan)
        return EditReceipt(summary=summary[:200])

    def optimize(self, candidate, diagnosis, ctx, *, skillopt_config=None):
        plan = self._try_skillopt_plan(diagnosis.summary)
        if plan is None:
            focus_paths = tuple(
                dict.fromkeys(
                    path
                    for finding in getattr(diagnosis, "findings", ())
                    for path in getattr(finding, "paths", ())
                )
            )
            self._generic_edit(candidate, diagnosis.summary, focus_paths, ctx)
            return
        config = self._effective_config(ctx, skillopt_config)
        self._optimize_request(candidate, diagnosis, config, ctx, plan=plan)

    @staticmethod
    def _optimize_request(candidate, diagnosis, config, ctx, *, plan=None):
        data = plan if plan is not None else skill_patch.document(diagnosis.summary)
        if data.get("schema") != PLAN:
            raise InvalidOperatorOutput("SkillOpt requires its reflection plan")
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
