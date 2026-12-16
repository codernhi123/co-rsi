# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""User-message block renderers for Wallace RSI's proposer, hypothesis, explanation, and lineage."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from library.algorithms.wallace.digester.cleaner import Wrapper
from library.algorithms.wallace.surfaces import HarnessSurfaces, SkillItem

from .model_bridge import clip_marker
from .system_prompts import agent_prompt
from .system_prompts import improver_prompt as prompts

NODE_PREFIX = "lineage_node:"


@dataclass(frozen=True, slots=True)
class ContextSection:
    """One named block of a user message."""

    name: str
    text: str


def render_task_wrapper(wrapper: Wrapper | None) -> str:
    """Render the shared task wrapper once before the focus digests; empty string if none."""
    if wrapper is None:
        return ""
    parts = [agent_prompt.TASK_WRAPPER_PART.format(at=at, text=text) for at, text in wrapper.parts()]
    return agent_prompt.TASK_WRAPPER.format(parts="\n".join(parts)) if parts else ""


def render_skill(
    skill: SkillItem,
    *,
    max_file_chars: int | None = None,
    max_skill_chars: int | None = None,
) -> str:
    """Render a skill folder's files with SKILL.md first and remaining files in path order."""
    lines = [f'<skill name="{skill.name}">']
    shown = 0
    all_paths = sorted(
        skill.files.keys() | skill.other_files.keys(),
        key=lambda p: (p != "SKILL.md", p),
    )
    for path in all_paths:
        if path in skill.other_files:
            text = prompts.SKILL_FILE_NOT_TEXT.format(size=skill.other_files.get(path, 0))
        else:
            raw = skill.files.get(path, "")
            text = raw if max_file_chars is None else clip_marker(raw, max_file_chars)
            over_cap = max_skill_chars is not None and shown + len(text) > max_skill_chars
            if over_cap and path != "SKILL.md":
                text = prompts.SKILL_FILE_NOT_SHOWN.format(chars=len(raw))
            else:
                shown += len(text)
        lines.extend([f'<skill_file path="{path}">', text.rstrip("\n"), "</skill_file>"])
    lines.append("</skill>")
    return "\n".join(lines)


def render_harness(
    node_id: str,
    surfaces: HarnessSurfaces,
    *,
    max_item_chars: int,
    label: str = prompts.PARENT_HARNESS_LABEL,
    max_skill_chars: int | None = None,
) -> str:
    """Render all four surfaces of a harness package."""
    lines = [
        prompts.HARNESS_HEADER.format(label=label, node_id=node_id),
        "",
        prompts.PROMPT_SECTIONS_HEADER.format(count=len(surfaces.prompt_sections)),
    ]
    if not surfaces.prompt_sections:
        lines.append(prompts.NONE_LISTED)
    for section in surfaces.prompt_sections:
        lines.extend(
            [
                f'<prompt_section name="{section.name}" priority="{section.priority}">',
                clip_marker(section.text.strip(), max_item_chars),
                "</prompt_section>",
            ]
        )
    lines.extend(["", prompts.SKILLS_HEADER.format(count=len(surfaces.skills))])
    if not surfaces.skills:
        lines.append(prompts.NONE_LISTED)
    for skill in surfaces.skills:
        lines.append(render_skill(skill, max_file_chars=max_item_chars, max_skill_chars=max_skill_chars))
    for surface, header in (("tool", prompts.TOOLS_HEADER), ("rail", prompts.RAILS_HEADER)):
        items = surfaces.items(surface)
        lines.extend(["", header.format(count=len(items))])
        if not items:
            lines.append(prompts.NONE_LISTED)
        for item in items:
            lines.extend(
                [
                    f'<{surface} name="{item.name}">',
                    clip_marker(item.text, max_item_chars),
                    f"</{surface}>",
                ]
            )
    return "\n".join(lines)


def format_result_count(counts: Mapping[str, Any] | None) -> str:
    """Format one task's frozen episode count."""
    if not counts:
        return prompts.NO_EPISODES
    episodes = int(counts.get("episodes") or 0)
    if episodes <= 0:
        return prompts.NO_EPISODES
    passes = int(counts.get("passes") or 0)
    return prompts.EPISODE_COUNT.format(passes=passes, episodes=episodes)


def result_line(task_id: str, results_map: Mapping[str, Mapping[str, Any]]) -> str:
    """Render one ``- task_id: passed X of Y episodes`` line."""
    return f"- {task_id}: {format_result_count(results_map.get(task_id))}"


def render_results(results_map: Mapping[str, Mapping[str, Any]], task_ids: Sequence[str]) -> str:
    """Render the parent's frozen results across ``task_ids``."""
    lines = [prompts.PARENT_RESULTS_HEADER]
    lines.extend(result_line(task_id, results_map) for task_id in task_ids)
    return "\n".join(lines)


def render_change(entry: Mapping[str, Any], *, is_root: bool) -> str:
    """Render one lineage node's ``<change>`` block (hypothesis, explanation, diff)."""
    node_id = str(entry.get("node_id") or "")
    derived = str(entry.get("derived_from") or "")
    lines = [f'<change node="{node_id}" parent="{derived}">']
    hyp = str(entry.get("hypothesis") or "").strip()
    if hyp:
        lines.extend(["<hypothesis>", hyp, "</hypothesis>"])
    exp = str(entry.get("explanation") or "").strip()
    if exp:
        lines.extend(["<explanation>", exp, "</explanation>"])
    diff_text = str(entry.get("diff") or "")
    if is_root:
        lines.append(prompts.ROOT_NO_DIFF)
    elif diff_text.strip():
        lines.extend(["<diff>", diff_text.rstrip(), "</diff>"])
    else:
        lines.append(prompts.NO_DIFF)
    lines.append("</change>")
    return "\n".join(lines)


def render_lineage_node(entry: Mapping[str, Any], task_ids: Sequence[str], change: str = "") -> str:
    """Render one lineage node's results block and optional change block."""
    node_id = str(entry.get("node_id") or "")
    results_map = entry.get("results") if isinstance(entry.get("results"), Mapping) else {}
    lines = [f"### {node_id}", *(result_line(task_id, results_map) for task_id in task_ids)]
    if change:
        lines.append(change)
    return "\n".join(lines)


def render_lineage_sections(
    lineage: Sequence[Mapping[str, Any]],
    *,
    root_surfaces: HarnessSurfaces | None,
    task_ids: Sequence[str],
    max_item_chars: int,
    max_skill_chars: int | None = None,
) -> list[ContextSection]:
    """Build lineage sections (root harness, header, each ancestor node block)."""
    if len(lineage) < 2:
        return []
    sections: list[ContextSection] = []
    if root_surfaces is not None:
        root_id = str(lineage[0].get("node_id") or "")
        sections.append(
            ContextSection(
                "lineage_root_harness",
                render_harness(
                    root_id,
                    root_surfaces,
                    max_item_chars=max_item_chars,
                    label=prompts.SEED_HARNESS_LABEL,
                    max_skill_chars=max_skill_chars,
                ),
            )
        )
    sections.append(ContextSection("lineage_header", prompts.LINEAGE_HEADER))
    for position, entry in enumerate(lineage):
        node_id = str(entry.get("node_id") or "")
        derived = str(entry.get("derived_from") or "")
        change = ""
        if derived and derived != "blank-root":
            change = render_change(entry, is_root=position == 0)
        sections.append(
            ContextSection(NODE_PREFIX + node_id, render_lineage_node(entry, task_ids, change))
        )
    return sections


def _joined_chars(sections: Sequence[ContextSection]) -> int:
    return sum(len(section.text) + 2 for section in sections)


def _with_trim_note(sections: list[ContextSection], dropped: list[str]) -> list[ContextSection]:
    if not dropped:
        return sections
    note = ContextSection(
        "lineage_trimmed",
        prompts.LINEAGE_TRIMMED.format(count=len(dropped), nodes=", ".join(dropped)),
    )
    at = next(
        (idx + 1 for idx, section in enumerate(sections) if section.name == "lineage_header"),
        0,
    )
    return [*sections[:at], note, *sections[at:]]


def trim_lineage(
    sections: Sequence[ContextSection], *, room: int
) -> tuple[list[ContextSection], list[str]]:
    """Drop oldest lineage nodes (and root harness) until sections fit inside ``room`` characters."""
    kept = list(sections)
    dropped: list[str] = []
    while _joined_chars(_with_trim_note(kept, dropped)) > room:
        nodes = [section for section in kept if section.name.startswith(NODE_PREFIX)]
        if len(nodes) < 2:
            break
        prefix_len = len(NODE_PREFIX)
        dropped.append(nodes[0].name[prefix_len:])
        kept = [
            section
            for section in kept
            if section is not nodes[0] and section.name != "lineage_root_harness"
        ]
    return _with_trim_note(kept, dropped), dropped
