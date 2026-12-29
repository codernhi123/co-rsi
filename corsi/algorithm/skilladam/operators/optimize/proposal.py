# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Request and apply bounded skill updates through the managed workspace."""

from corsi.algorithm.skilladam.patch import apply
from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding, EditReceipt, EditTask
from corsi.orchestration.operator.shared.structured_prompt import invoke
from corsi.substrate.configuration import fields


class SkillProposal(OptimizeOperator):
    required_capabilities = ("model",)
    train_only_context = True

    @staticmethod
    def normalize_config(config, *, base_dir):
        return fields(config, {})

    def edit(self, workspace, request, ctx):
        if isinstance(request, EditTask):
            notes = dict(request.stage_notes or {})
            cfg = dict(getattr(ctx, "config", None) or {})
            if "memory" in notes:
                path = (
                    request.focus_paths[0]
                    if request.focus_paths
                    else str(notes.get("path") or cfg.get("path") or "")
                )
                if not path:
                    raise ValueError("SkillProposal requires a target path in focus_paths")
                budget = int(cfg.get("budget", notes.get("budget", 1)))
                patch_attempts = int(cfg.get("patch_attempts", notes.get("patch_attempts", 1)))
                memory = dict(notes.get("memory") or {})
                train = tuple(notes.get("train") or ())
                self._propose(
                    workspace,
                    path=path,
                    memory=memory,
                    budget=budget,
                    patch_attempts=patch_attempts,
                    train=train,
                    ctx=ctx,
                )
                return EditReceipt(summary=f"skilladam proposal for {path}"[:200])
            feedback = "\n".join(request.feedback)
            summary = f"{request.instruction}\n{feedback}".strip()
            findings = (
                (
                    DiagnosticFinding(
                        observation=request.instruction[:200] or "edit task",
                        hypothesis=summary[:200] or "apply requested edit",
                        task_ids=(),
                        paths=tuple(request.focus_paths),
                        components=(),
                        insufficient_evidence="",
                    ),
                )
                if request.focus_paths
                else ()
            )
            diagnosis = DiagnosisReport(
                parent_snapshot_id=workspace.parent_id,
                summary=summary,
                findings=findings,
            )
        else:
            diagnosis = request
        self.optimize(workspace, diagnosis, ctx)
        return EditReceipt(summary=diagnosis.summary[:200])

    @staticmethod
    def optimize(candidate, diagnosis, ctx):
        if getattr(ctx, "llm", None) is None:
            raise ValueError("SkillProposal requires model capability")
        from corsi.orchestration.operator.optimize.llm_patch_mutator import LLMPatchMutator

        LLMPatchMutator("Improve the targeted skill based on the edit instruction.").optimize(
            candidate, diagnosis, ctx
        )

    @staticmethod
    def _propose(candidate, *, path: str, memory: dict, budget: int, patch_attempts: int, train: tuple, ctx):
        original = candidate.read_bytes(path).decode("utf-8")
        error = ""
        base_payload = dict(
            path=path,
            memory=dict(memory),
            budget=budget,
            patch_attempts=patch_attempts,
            train=list(train),
        )
        for attempt in range(patch_attempts):
            reply = invoke(ctx, f"skilladam-proposal-{attempt}", (
                "Improve the skill using the Train evidence and previous issue attempts. Prefer reusable changes, "
                "never copy case answers. Return only a unified diff for the given path, with at most budget hunks; "
                "return empty text if no change is justified."
            ), dict(base_payload, skill=original, previous_error=error))
            if not reply.strip():
                break
            try:
                revised = apply(original, reply, path, budget)
            except ValueError as exc:
                error = str(exc)
                continue
            if "\0" not in revised and revised.strip() and revised != original:
                candidate.write_bytes(path, revised.encode("utf-8"))
                ctx.record("skilladam-patch", dict(patch=reply))
                return
            error = "Patch produced empty, unchanged or invalid skill text"
        ctx.record("skilladam-patch", dict(patch="", reason=error or "No proposal"))
