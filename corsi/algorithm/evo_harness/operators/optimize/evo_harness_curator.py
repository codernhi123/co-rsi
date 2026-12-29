# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Two-level topic + general skill curator for Evo-Harness."""

from __future__ import annotations

import json
from collections import defaultdict

from corsi.algorithm.evo_harness import prompt_templates
from corsi.algorithm.evo_harness.config import PLAN
from corsi.algorithm.evo_harness.shared import (
    SkillRecord,
    apply_general_curation,
    apply_topic_curation,
    format_signals,
    format_skill_markdown,
    parse_skills,
    render_skill_tree,
    skill_path,
    slugify,
    truncate,
)
from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding, EditReceipt, EditTask
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import fields


def _invoke_curator(ctx, name: str, system_prompt: str, user_message: str) -> str:
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]
    if ctx.record is None:
        raise ValueError("Managed model and artifact capabilities are required")
    ctx.record(f"{name}-input", {"messages": messages})
    output, _ = invoke_worker(ctx, f"{name}-response", messages=messages, error_artifact=f"{name}-error")
    return output


class EvoHarnessCurator(OptimizeOperator):
    """Compile batch proposals and failure patterns into topic and general SKILL.md updates."""

    implementation_dependencies = (prompt_templates,)
    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    def edit(self, workspace, request, ctx):
        if isinstance(request, EditTask):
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
            notes = dict(request.stage_notes or {})
        else:
            diagnosis = request
            notes = {}
        self.optimize(workspace, diagnosis, ctx, evo_harness=notes.get("evo_harness"))
        return EditReceipt(summary=diagnosis.summary[:200])

    @staticmethod
    def optimize(candidate, diagnosis, ctx, *, evo_harness=None):
        def _fallback():
            from corsi.orchestration.operator.optimize.llm_patch_mutator import LLMPatchMutator

            LLMPatchMutator("Update skills based on the edit instruction.").optimize(candidate, diagnosis, ctx)

        try:
            plan = json.loads(diagnosis.summary)
        except (TypeError, ValueError) as exc:
            if getattr(ctx, "llm", None) is not None:
                _fallback()
                return
            raise InvalidOperatorOutput("Evo-Harness curator requires JSON diagnosis plan") from exc
        if not isinstance(plan, dict) or plan.get("schema") != PLAN:
            if getattr(ctx, "llm", None) is not None:
                _fallback()
                return
            raise InvalidOperatorOutput("Evo-Harness curator requires its reflection plan")
        if evo_harness is None:
            if getattr(ctx, "llm", None) is not None:
                _fallback()
                return
            raise InvalidOperatorOutput("EvoHarnessCurator requires evo_harness config in stage_notes")

        config = evo_harness
        layout = config["skill_layout"]
        max_skills_per_topic = config["max_skills_per_topic"]
        max_general_skills = config["max_general_skills"]
        min_general_failures = config["min_general_failures"]
        feedback_level = config["feedback_level"]
        max_failed_summaries = config["max_failed_summaries"]

        current_files = {path: candidate.read_bytes(path) for path in candidate.list_paths()}
        existing_records = parse_skills(current_files)

        topic_skills: dict[str, dict[str, dict]] = defaultdict(dict)
        general_skills: dict[str, dict] = {}
        general_paths: dict[str, str] = {}
        topic_paths: dict[tuple[str, str], str] = {}

        for rec in existing_records:
            if rec.level == "topic" and rec.topic:
                topic_skills[rec.topic][rec.skill_name] = {
                    "description": rec.description,
                    "body": rec.body,
                }
                topic_paths[(rec.topic, rec.skill_name)] = rec.path
            elif rec.level == "general":
                general_skills[rec.skill_name] = {
                    "description": rec.description,
                    "body": rec.body,
                }
                general_paths[rec.skill_name] = rec.path

        stats = {
            "topic_added": 0,
            "topic_merged": 0,
            "topic_skipped": 0,
            "general_added": 0,
            "general_updated": 0,
            "general_deleted": 0,
        }

        writes: dict[str, bytes] = {}
        deletes: set[str] = set()

        # 1. CompileTaskType: topic-level skill curation
        proposals = plan.get("proposals") or []
        if config["enable_topic_skills"] and proposals:
            by_topic: dict[str, list[dict]] = defaultdict(list)
            for prop in proposals:
                if isinstance(prop, dict) and prop.get("name") and prop.get("content"):
                    tname = slugify(prop.get("topic", "general"), fallback="general")
                    by_topic[tname].append(prop)

            for topic in sorted(by_topic):
                tproposals = by_topic[topic]
                existing_for_topic = topic_skills.get(topic, {})
                existing_list = (
                    "\n".join(
                        f"- **{name}**: {entry['description']}"
                        for name, entry in sorted(existing_for_topic.items())
                    )
                    if existing_for_topic
                    else "(empty)"
                )
                proposals_lines = []
                for prop in tproposals:
                    proposals_lines.append(
                        f"### [{prop.get('action', 'NEW')}] {prop.get('name', '?')}\n"
                        f"  Source: {prop.get('source_task', '?')}\n"
                        f"  Description: {truncate(prop.get('description', ''), 150)}\n"
                        f"  Content: {truncate(prop.get('content', ''), 300)}"
                    )
                prompt = prompt_templates.TOPIC_CURATOR_PROMPT.format(
                    topic=topic,
                    n_skills=len(existing_for_topic),
                    max_skills=max_skills_per_topic,
                    existing_skills_list=existing_list,
                    proposals_list="\n\n".join(proposals_lines),
                )
                resp = _invoke_curator(
                    ctx,
                    f"evo-harness-topic-{topic}",
                    prompt,
                    "Review the proposals above and output your curation decisions.",
                )
                updated_topic, tstats = apply_topic_curation(
                    resp,
                    tproposals,
                    existing_for_topic,
                    max_skills=max_skills_per_topic,
                )
                stats["topic_added"] += tstats["added"]
                stats["topic_merged"] += tstats["merged"]
                stats["topic_skipped"] += tstats["skipped"]

                for sname, entry in updated_topic.items():
                    old = existing_for_topic.get(sname)
                    if old is not None and old == entry:
                        continue
                    rel_path, dir_name = skill_path("topic", sname, topic=topic, layout=layout)
                    old_path = topic_paths.get((topic, sname))
                    if old_path and old_path in current_files:
                        rel_path = old_path
                        dir_name = old_path.split("/")[-2]
                    md = format_skill_markdown(
                        dir_name=dir_name,
                        skill_name=sname,
                        description=entry["description"],
                        body=entry["body"],
                        level="topic",
                        topic=topic,
                    )
                    if "\0" in md or candidate.access(rel_path) != "editable":
                        continue
                    encoded = md.encode("utf-8")
                    if current_files.get(rel_path) != encoded:
                        writes[rel_path] = encoded
                        topic_skills[topic][sname] = entry

        # 2. CompileCrossTask: general cross-task skill curation
        failed_summaries = plan.get("failed_summaries") or []
        if config["enable_general_skills"] and len(failed_summaries) >= min_general_failures:
            summary_lines = []
            for item in failed_summaries[:max_failed_summaries]:
                parts = [f"### Task {item.get('task_id', '?')}"]
                if item.get("trajectory_signals"):
                    parts.append(f"Signals: {format_signals(item['trajectory_signals'])}")
                if feedback_level != "minimal" and item.get("compressed_trajectory"):
                    limit = 400 if feedback_level == "standard" else 1000
                    parts.append(f"Trajectory:\n{truncate(item['compressed_trajectory'], limit)}")
                if feedback_level != "minimal" and item.get("feedback_analysis"):
                    limit = 400 if feedback_level == "standard" else 1000
                    parts.append(f"Analysis:\n{truncate(item['feedback_analysis'], limit)}")
                elif item.get("eval_result"):
                    parts.append(f"Result: {truncate(item['eval_result'], 300)}")
                if item.get("proposal_summary"):
                    parts.append(f"Proposal: {truncate(item['proposal_summary'], 200)}")
                summary_lines.append("\n".join(parts))

            gen_list = (
                "\n".join(
                    f"- **{name}**: {entry['description']}\n  Preview: {truncate(entry['body'], 150)}"
                    for name, entry in sorted(general_skills.items())
                )
                if general_skills
                else "(empty)"
            )
            prompt = prompt_templates.GENERAL_CURATOR_PROMPT.format(
                n_failed=len(failed_summaries),
                failed_summaries="\n\n".join(summary_lines),
                n_general=len(general_skills),
                max_general=max_general_skills,
                general_skills_list=gen_list,
                min_general_failures=min_general_failures,
            )
            resp = _invoke_curator(
                ctx,
                "evo-harness-general",
                prompt,
                "Analyze the cross-task failure patterns and output your curation decisions.",
            )
            updated_general, deleted_names, gstats = apply_general_curation(
                resp,
                general_skills,
                max_general=max_general_skills,
            )
            stats["general_added"] += gstats["added"]
            stats["general_updated"] += gstats["updated"]
            stats["general_deleted"] += gstats["deleted"]

            for sname in deleted_names:
                rel_path = general_paths.get(sname)
                if rel_path and rel_path in current_files and candidate.access(rel_path) == "editable":
                    deletes.add(rel_path)
                    writes.pop(rel_path, None)

            for sname, entry in updated_general.items():
                old = general_skills.get(sname)
                if old is not None and old == entry:
                    continue
                rel_path, dir_name = skill_path("general", sname, layout=layout)
                old_path = general_paths.get(sname)
                if old_path and old_path in current_files:
                    rel_path = old_path
                    dir_name = old_path.split("/")[-2]
                md = format_skill_markdown(
                    dir_name=dir_name,
                    skill_name=sname,
                    description=entry["description"],
                    body=entry["body"],
                    level="general",
                )
                if "\0" in md or candidate.access(rel_path) != "editable":
                    continue
                encoded = md.encode("utf-8")
                if current_files.get(rel_path) != encoded:
                    writes[rel_path] = encoded
                    deletes.discard(rel_path)

        # Apply workspace writes and deletes
        for rel_path in sorted(deletes):
            candidate.delete(rel_path)
        for rel_path in sorted(writes):
            candidate.write_bytes(rel_path, writes[rel_path])

        # Optionally update skills/SKILL_TREE.md when skills changed
        if config["write_skill_tree"] and (writes or deletes):
            tree_path = "skills/SKILL_TREE.md"
            if candidate.access(tree_path) == "editable":
                after_files = {path: candidate.read_bytes(path) for path in candidate.list_paths()}
                after_skills: list[SkillRecord] = parse_skills(after_files)
                tree_bytes = render_skill_tree(after_skills).encode("utf-8")
                if current_files.get(tree_path) != tree_bytes:
                    candidate.write_bytes(tree_path, tree_bytes)

        ctx.record("evo-harness-curation", stats)
