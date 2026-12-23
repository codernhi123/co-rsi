# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared skill-harness storage, trajectory compression, and curation parsers for Evo-Harness."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass

import yaml

from corsi.kernel.evaluation.evaluator import operator_feedback

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)
_KEBAB_RE = re.compile(r"[^a-z0-9-]+")
_META_TAGS = ("TOPIC:", "ACTION:", "TARGET:", "NAME:", "DESCRIPTION:")
_TOPIC_MARKERS = ("ACCEPT:", "MERGE:", "SKIP:", "NO_PROPOSALS")
_GENERAL_MARKERS = ("NEW_GENERAL:", "UPDATE_GENERAL:", "DELETE_GENERAL:", "NO_PATTERNS")


@dataclass(frozen=True)
class SkillRecord:
    """In-memory representation of a single SKILL.md entry in the workspace."""

    path: str
    dir_name: str
    skill_name: str
    level: str  # "topic" | "general" | "seed"
    topic: str  # non-empty when level == "topic"
    description: str
    body: str


def slugify(value: str, fallback: str = "general") -> str:
    cleaned = _KEBAB_RE.sub("-", str(value or "").strip().lower()).strip("-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    return cleaned or fallback


def truncate(text: str, limit: int = 300) -> str:
    text = str(text or "")
    return text[:limit] + "..." if len(text) > limit else text


def truncate_description(text: str, limit: int = 200) -> str:
    """Trim a single-line skill description cleanly at a word boundary."""
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    clipped = cleaned[:limit].rsplit(" ", 1)[0].rstrip(",;:-—")
    return clipped if len(clipped) >= limit // 2 else cleaned[:limit].rstrip()


_TRAILING_NOTE_RE = re.compile(
    r"^(no deletions?|note|notes|summary|rationale|explanation)\s*:",
    re.IGNORECASE,
)


def strip_curator_trailing_notes(content: str) -> str:
    """Drop non-bullet curator meta-commentary appended at the end of skill content."""
    lines = str(content or "").strip().splitlines()
    while lines:
        last = lines[-1].strip()
        if not last:
            lines.pop()
            continue
        if _TRAILING_NOTE_RE.match(last):
            lines.pop()
            continue
        break
    return "\n".join(lines).strip()


def skill_path(level: str, skill_name: str, *, topic: str = "", layout: str = "flat") -> tuple[str, str]:
    """Return (workspace_relative_path, frontmatter_name) for a skill."""
    clean_name = slugify(skill_name, fallback="skill")
    if level == "topic":
        clean_topic = slugify(topic, fallback="general")
        if layout == "nested":
            return f"skills/topic/{clean_topic}/{clean_name}/SKILL.md", clean_name
        dir_name = f"topic--{clean_topic}--{clean_name}"
        return f"skills/{dir_name}/SKILL.md", dir_name
    if level == "general":
        if layout == "nested":
            return f"skills/general/{clean_name}/SKILL.md", clean_name
        dir_name = f"general--{clean_name}"
        return f"skills/{dir_name}/SKILL.md", dir_name
    raise ValueError(f"Unsupported Evo-Harness skill level: {level!r}")


def format_skill_markdown(
    *,
    dir_name: str,
    skill_name: str,
    description: str,
    body: str,
    level: str,
    topic: str = "",
) -> str:
    """Render SKILL.md with valid YAML frontmatter compatible with LiteAgent and a-evolve."""
    desc = truncate_description(description or f"Guidance for {skill_name}", limit=200)
    meta = {
        "name": dir_name,
        "description": desc,
        "level": level,
        "skill_name": skill_name,
    }
    if level == "topic" and topic:
        meta["topic"] = topic
    header = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).strip()
    return f"---\n{header}\n---\n\n{body.strip()}\n"


def parse_skills(files: dict[str, bytes]) -> list[SkillRecord]:
    """Parse all SKILL.md entries from a snapshot or CandidateWorkspace file mapping."""
    records: list[SkillRecord] = []
    for path in sorted(files):
        if not path.startswith("skills/") or not path.endswith("/SKILL.md"):
            continue
        parts = path.split("/")
        if any(part.startswith("_") or part == "disabled" for part in parts[1:-1]):
            continue
        raw = files[path]
        if hasattr(raw, "content"):
            raw = raw.content
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        meta: dict = {}
        body = text.strip()
        match = _FRONTMATTER_RE.match(text)
        if match:
            try:
                loaded = yaml.safe_load(match.group(1))
                if isinstance(loaded, dict):
                    meta = loaded
            except yaml.YAMLError:
                meta = {}
            body = match.group(2).strip()
        dir_name = parts[-2]
        level = str(meta.get("level") or "").strip().lower()
        topic = str(meta.get("topic") or "").strip()
        skill_name = str(meta.get("skill_name") or "").strip()

        if not level:
            if len(parts) == 5 and parts[1] == "topic":
                level = "topic"
                topic = topic or parts[2]
                skill_name = skill_name or parts[3]
            elif len(parts) == 4 and parts[1] == "general":
                level = "general"
                skill_name = skill_name or parts[2]
            elif len(parts) == 3 and dir_name.startswith("topic--"):
                chunks = dir_name.split("--", 2)
                if len(chunks) == 3:
                    level = "topic"
                    topic = topic or chunks[1]
                    skill_name = skill_name or chunks[2]
                else:
                    level = "seed"
                    skill_name = skill_name or dir_name
            elif len(parts) == 3 and dir_name.startswith("general--"):
                level = "general"
                skill_name = skill_name or dir_name.split("--", 1)[1]
            else:
                level = "seed"
                skill_name = skill_name or str(meta.get("name") or dir_name)
        else:
            skill_name = skill_name or str(meta.get("name") or dir_name)

        description = str(meta.get("description") or "").strip()
        records.append(
            SkillRecord(
                path=path,
                dir_name=dir_name,
                skill_name=skill_name,
                level=level,
                topic=topic,
                description=description,
                body=body,
            )
        )
    return records


def render_skill_tree(skills: list[SkillRecord]) -> str:
    """Build SKILL_TREE.md matching a-evolve's update_skill_tree."""
    if not skills:
        return "# Skill Tree\n\nNo skills yet.\n"
    lines = ["# Skill Tree", "", f"Total: {len(skills)}", ""]
    grouped: dict[str, list[SkillRecord]] = defaultdict(list)
    for skill in skills:
        if skill.level == "topic" and skill.topic:
            grouped[f"topic/{skill.topic}"].append(skill)
        else:
            grouped[skill.level].append(skill)
    for group in sorted(grouped):
        lines.append(f"## {group}/")
        for skill in sorted(grouped[group], key=lambda item: item.skill_name):
            lines.append(f"- **{skill.skill_name}**: {skill.description}")
        lines.append("")
    return "\n".join(lines)


def format_existing_skills_section(skills: list[SkillRecord], limit: int = 30) -> str:
    if not skills:
        return ""
    lines = []
    for skill in skills[:limit]:
        prefix = f"[{skill.level}:{skill.topic}] " if skill.level == "topic" and skill.topic else f"[{skill.level}] "
        lines.append(f"- {prefix}{skill.skill_name}: {skill.description}")
    return f"## Existing skills ({len(skills)})\n" + "\n".join(lines)


def extract_trajectory_signals(trace) -> dict:
    """Extract structured behavioral signals from a CO-RSI task trace."""
    n_turns = 0
    n_tool_calls = 0
    n_errors = 0
    n_timeouts = 0
    tools_used: dict[str, int] = {}
    commands_run: list[str] = []
    error_snippets: list[str] = []

    events = trace if isinstance(trace, list) else []
    for entry in events:
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("kind") or entry.get("type") or entry.get("role") or "").lower()
        if kind in ("model_call", "assistant", "turn"):
            n_turns += 1
        if kind == "tool_call" or entry.get("tool") or entry.get("tool_calls"):
            tool_name = str(entry.get("tool") or entry.get("executed_name") or "").strip()
            if tool_name:
                n_tool_calls += 1
                tools_used[tool_name] = tools_used.get(tool_name, 0) + 1
                args = entry.get("args") or {}
                if isinstance(args, dict):
                    cmd = args.get("cmd") or args.get("command") or args.get("code") or args.get("query") or ""
                    if cmd:
                        commands_run.append(str(cmd)[:80])
                result_text = str(entry.get("result") or entry.get("model_result") or "")
                low = result_text.lower()
                if "error" in low[:120] or "traceback" in low[:200]:
                    n_errors += 1
                    error_snippets.append(result_text[:120])
                if "timeout" in low or "timed out" in low:
                    n_timeouts += 1
            for tc in entry.get("tool_calls") or []:
                if isinstance(tc, dict):
                    n_tool_calls += 1
                    fn = tc.get("function")
                    if isinstance(fn, dict):
                        fn = fn.get("name", "")
                    fn = str(fn or tc.get("name") or "tool")
                    tools_used[fn] = tools_used.get(fn, 0) + 1
        elif kind == "tool":
            content = str(entry.get("content") or "")
            low = content.lower()
            if "error" in low[:120] or "traceback" in low[:200]:
                n_errors += 1
                error_snippets.append(content[:120])
            if "timeout" in low or "timed out" in low:
                n_timeouts += 1

    counts: dict[str, int] = {}
    for cmd in commands_run:
        counts[cmd] = counts.get(cmd, 0) + 1
    repeated = [cmd for cmd, count in counts.items() if count >= 3]
    return {
        "n_turns": n_turns,
        "n_tool_calls": n_tool_calls,
        "n_errors": n_errors,
        "n_timeouts": n_timeouts,
        "tools_used": tools_used,
        "repeated_commands": repeated,
        "error_snippets": error_snippets[:5],
    }


def format_signals(signals: dict) -> str:
    parts = [
        f"turns={signals.get('n_turns', 0)}",
        f"tool_calls={signals.get('n_tool_calls', 0)}",
        f"errors={signals.get('n_errors', 0)}",
        f"timeouts={signals.get('n_timeouts', 0)}",
    ]
    tools = signals.get("tools_used") or {}
    if tools:
        parts.append("tools=[" + ", ".join(f"{name}:{count}" for name, count in sorted(tools.items())) + "]")
    if signals.get("repeated_commands"):
        parts.append("repeated=[" + "; ".join(signals["repeated_commands"][:3]) + "]")
    return " | ".join(parts)


def compress_trajectory(trace, output: str = "", *, max_chars: int = 2000) -> str:
    """Compress a task trace into head + errors + tail within max_chars."""
    steps: list[str] = []
    events = trace if isinstance(trace, list) else []
    step_num = 0
    for entry in events:
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("kind") or entry.get("type") or entry.get("role") or "").lower()
        if kind == "tool_call" or entry.get("tool"):
            step_num += 1
            tool_name = str(entry.get("tool") or entry.get("executed_name") or "tool")
            args = entry.get("args")
            args_str = truncate(json.dumps(args, ensure_ascii=False) if not isinstance(args, str) else args, 150)
            steps.append(f"[Step {step_num}] {tool_name}({args_str})")
            res = str(entry.get("result") or entry.get("model_result") or "")
            if res:
                steps.append(f"  -> {truncate(res, 200)}")
        elif kind in ("assistant", "model_call"):
            content = str(entry.get("content") or entry.get("output") or entry.get("text") or "").strip()
            if content:
                step_num += 1
                steps.append(f"[Step {step_num}] respond: {truncate(content, 200)}")
        elif kind == "tool":
            content = str(entry.get("content") or "").strip()
            if content:
                steps.append(f"  -> {truncate(content, 200)}")
        elif kind == "user":
            content = str(entry.get("content") or "").strip()
            if content:
                steps.append(f"[User] {truncate(content, 200)}")

    if output:
        steps.append(f"[Final Output] {truncate(output, 400)}")
    if not steps:
        return "(no trajectory recorded)"

    full = "\n".join(steps)
    if len(full) <= max_chars:
        return full

    head = steps[:6]
    tail = steps[-5:]
    middle_slice = steps[6:-5]
    errors = [s for s in middle_slice if "error" in s.lower() or "traceback" in s.lower()]
    middle = errors[:5] if errors else ["  ... (truncated) ..."]
    return truncate("\n".join(head + middle + tail), max_chars)


def build_eval_feedback(item: dict, *, primary_metric: str, passed: bool, feedback_level: str) -> str:
    """Build grounded evaluation feedback respecting minimal/standard/full levels."""
    score = (item.get("scores") or {}).get(primary_metric)
    status = item.get("status", "unknown")
    if passed:
        return f"PASSED (status={status}, {primary_metric}={score})"
    if feedback_level == "minimal":
        return f"FAILED (status={status}, {primary_metric}={score})"

    parts = [f"FAILED (status={status}, {primary_metric}={score})"]
    if item.get("failure_reason"):
        parts.append(f"Failure reason: {item['failure_reason']}")
    public_fb = item.get("public_feedback")
    if public_fb:
        fb_text = json.dumps(public_fb, ensure_ascii=False) if not isinstance(public_fb, str) else public_fb
        limit = 1000 if feedback_level == "standard" else 3000
        parts.append(f"Feedback details:\n{truncate(fb_text, limit)}")
    return "\n".join(parts)


def task_instruction_text(public_input) -> str:
    if isinstance(public_input, str):
        return public_input
    if isinstance(public_input, dict):
        for key in ("prompt", "question", "instruction", "problem_statement", "task"):
            val = public_input.get(key)
            if isinstance(val, str) and val.strip():
                return val
        return json.dumps(public_input, ensure_ascii=False)
    return str(public_input or "")


def evidence_rows(report: dict) -> list[dict]:
    """Read Train-only operator feedback items from a rollout report."""
    return list(operator_feedback(report)["items"])


def parse_proposal(resp: str, task_id: str) -> dict | None:
    """Parse structured solver reflection response into a proposal dict (aligned with a-evolve)."""
    if not resp or not isinstance(resp, str):
        return None
    if re.search(r"^\s*ACTION:\s*NONE\b", resp, re.IGNORECASE | re.MULTILINE):
        return None

    proposal = {
        "source_task": task_id,
        "topic": "general",
        "action": "NEW",
        "target": "",
        "name": "",
        "description": "",
        "content": "",
    }
    for line in resp.splitlines():
        stripped = line.strip()
        upper = stripped.upper()
        if upper.startswith("TOPIC:"):
            proposal["topic"] = slugify(stripped.split(":", 1)[1], fallback="general")
        elif upper.startswith("ACTION:"):
            proposal["action"] = stripped.split(":", 1)[1].strip().upper()
        elif upper.startswith("TARGET:"):
            proposal["target"] = slugify(stripped.split(":", 1)[1], fallback="")
        elif upper.startswith("NAME:"):
            proposal["name"] = slugify(stripped.split(":", 1)[1], fallback="")
        elif upper.startswith("DESCRIPTION:"):
            proposal["description"] = truncate_description(stripped.split(":", 1)[1], limit=200)

    if proposal["action"] == "NONE":
        return None

    idx = resp.upper().find("CONTENT:")
    if idx >= 0:
        raw_content = resp[idx + len("CONTENT:"):].strip()
        lines = raw_content.splitlines()
        while lines:
            last = lines[-1].strip().upper()
            if any(last.startswith(tag) for tag in _META_TAGS):
                lines.pop()
            else:
                break
        proposal["content"] = "\n".join(lines).strip()

    if proposal["action"] == "ENHANCE" and proposal["target"] and not proposal["name"]:
        proposal["name"] = proposal["target"]
    if not proposal["name"]:
        proposal["name"] = f"skill-{slugify(task_id[:20], fallback='task')}"
    if not proposal["content"]:
        return None
    if not proposal["description"]:
        proposal["description"] = f"Reusable procedure for {proposal['topic']} tasks ({proposal['name']})"
    return proposal


def _fuzzy_match(raw: str, names: set[str]) -> str | None:
    clean = slugify(raw, fallback="")
    if not clean:
        return None
    if clean in names:
        return clean
    for name in sorted(names):
        if clean in name or name in clean:
            return name
    return None


def apply_topic_curation(
    text: str,
    proposals: list[dict],
    existing: dict[str, dict],
    *,
    max_skills: int,
) -> tuple[dict[str, dict], dict[str, int]]:
    """Parse TOPIC_CURATOR_PROMPT output and apply ACCEPT / MERGE / SKIP to topic skills."""
    proposal_map = {p["name"]: p for p in proposals if p.get("name")}
    updated = {name: dict(entry) for name, entry in existing.items()}
    existing_names = set(updated.keys())
    count = len(updated)
    stats = {"added": 0, "merged": 0, "skipped": 0}

    if not text or "NO_PROPOSALS" in text.upper():
        return updated, stats

    lines = text.splitlines()
    for line_idx, line in enumerate(lines):
        stripped = line.strip()
        upper = stripped.upper()
        if upper.startswith("ACCEPT:"):
            pname = _fuzzy_match(stripped.split(":", 1)[1], set(proposal_map.keys()))
            if pname and pname not in existing_names:
                if count < max_skills:
                    prop = proposal_map.get(pname, {})
                    updated[pname] = {
                        "description": prop.get("description", ""),
                        "body": prop.get("content", ""),
                    }
                    existing_names.add(pname)
                    count += 1
                    stats["added"] += 1
                else:
                    stats["skipped"] += 1
        elif upper.startswith("MERGE:"):
            parts_str = stripped.split(":", 1)[1].strip()
            split_match = re.split(r"\s+INTO\s+", parts_str, maxsplit=1, flags=re.IGNORECASE)
            if len(split_match) == 2:
                pname = _fuzzy_match(split_match[0], set(proposal_map.keys()))
                tname = _fuzzy_match(split_match[1], existing_names)
                if pname and tname:
                    after = "\n".join(lines[line_idx + 1:])
                    new_content = ""
                    nc_match = re.search(r"NEW_CONTENT:\s*", after, re.IGNORECASE)
                    if nc_match:
                        chunk = after[nc_match.end():]
                        cut = len(chunk)
                        for marker in _TOPIC_MARKERS:
                            m = re.search(rf"^\s*{re.escape(marker)}", chunk, re.IGNORECASE | re.MULTILINE)
                            if m and m.start() < cut:
                                cut = m.start()
                        new_content = strip_curator_trailing_notes(chunk[:cut])
                    if not new_content:
                        new_content = strip_curator_trailing_notes(proposal_map.get(pname, {}).get("content", ""))
                    if new_content:
                        old_desc = updated.get(tname, {}).get("description", "")
                        updated[tname] = {
                            "description": old_desc or proposal_map.get(pname, {}).get("description", ""),
                            "body": new_content,
                        }
                        stats["merged"] += 1
        elif upper.startswith("SKIP:"):
            stats["skipped"] += 1

    return updated, stats


def apply_general_curation(
    text: str,
    existing: dict[str, dict],
    *,
    max_general: int,
) -> tuple[dict[str, dict], set[str], dict[str, int]]:
    """Parse GENERAL_CURATOR_PROMPT output and apply NEW_GENERAL / UPDATE_GENERAL / DELETE_GENERAL."""
    updated = {name: dict(entry) for name, entry in existing.items()}
    deleted: set[str] = set()
    existing_names = set(updated.keys())
    count = len(updated)
    stats = {"added": 0, "updated": 0, "deleted": 0}

    if not text or "NO_PATTERNS" in text.upper():
        return updated, deleted, stats

    lines = text.splitlines()
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        upper = stripped.upper()

        if upper.startswith("NEW_GENERAL:"):
            name = slugify(stripped.split(":", 1)[1], fallback="")
            desc, content = "", ""
            i += 1
            while i < len(lines):
                sl = lines[i].strip()
                su = sl.upper()
                if any(su.startswith(marker) for marker in _GENERAL_MARKERS):
                    break
                if su.startswith("DESCRIPTION:"):
                    desc = truncate_description(sl.split(":", 1)[1], limit=200)
                elif su.startswith("CONTENT:"):
                    cl: list[str] = []
                    i += 1
                    while i < len(lines):
                        cur_u = lines[i].strip().upper()
                        if any(cur_u.startswith(marker) for marker in _GENERAL_MARKERS):
                            break
                        cl.append(lines[i])
                        i += 1
                    content = strip_curator_trailing_notes("\n".join(cl))
                    break
                i += 1
            can_add = bool(name and content) and name not in existing_names
            if can_add and count < max_general:
                updated[name] = {
                    "description": desc or f"General strategy for {name}",
                    "body": content,
                }
                existing_names.add(name)
                deleted.discard(name)
                count += 1
                stats["added"] += 1
            continue

        if upper.startswith("UPDATE_GENERAL:"):
            matched = _fuzzy_match(stripped.split(":", 1)[1], existing_names)
            content = ""
            i += 1
            while i < len(lines):
                sl = lines[i].strip()
                su = sl.upper()
                if any(su.startswith(marker) for marker in _GENERAL_MARKERS):
                    break
                if su.startswith("NEW_CONTENT:") or su.startswith("CONTENT:"):
                    cl = []
                    i += 1
                    while i < len(lines):
                        cur_u = lines[i].strip().upper()
                        if any(cur_u.startswith(marker) for marker in _GENERAL_MARKERS):
                            break
                        cl.append(lines[i])
                        i += 1
                    content = strip_curator_trailing_notes("\n".join(cl))
                    break
                i += 1
            if matched and content:
                old_desc = updated.get(matched, {}).get("description", "")
                updated[matched] = {"description": old_desc, "body": content}
                stats["updated"] += 1
            continue

        if upper.startswith("DELETE_GENERAL:"):
            matched = _fuzzy_match(stripped.split(":", 1)[1], existing_names)
            if matched:
                updated.pop(matched, None)
                existing_names.discard(matched)
                deleted.add(matched)
                count = max(0, count - 1)
                stats["deleted"] += 1
            i += 1
            continue

        i += 1

    return updated, deleted, stats
