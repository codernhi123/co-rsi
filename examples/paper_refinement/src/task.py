# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare public Paper task inputs for the managed Artifact Diagnose and Patch."""

import re
from dataclasses import asdict

from corsi.adapters.benchmark.paper.document import includes
from corsi.adapters.benchmark.paper.evidence import EvidenceIndex, check_citations, check_numbers
from corsi.adapters.benchmark.paper.judge.rubric import EXPERIMENT_DIMENSIONS, GENERAL_DIMENSIONS
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.substrate.configuration import fields, integer, text
from corsi.orchestration.operator.diagnose.artifact import ArtifactDiagnosisInput
from corsi.orchestration.operator.optimize.artifact import ArtifactPatchInput

DIMENSIONS = (*GENERAL_DIMENSIONS, *EXPERIMENT_DIMENSIONS, "l0_integrity")

REVIEW_INSTRUCTIONS = """The parent is a LaTeX paper refined under frozen evidence. section_feedback
lists, per Train task, the section path, deterministic L0 warnings (undefined or unlisted citations,
numbers absent from the evidence) and the weakest General rubric dimensions with the reviewer's
weaknesses. evidence_whitelist lists the only numbers, citations and claims the paper may use.

- Each finding must name the section file(s) to edit in paths (never evidence files or the
  bibliography) and the rubric dimension(s) or l0_integrity in components.
- observation quotes the evidence: the L0 warning text, the reviewer weakness, or a short exact
  excerpt of the paper. hypothesis states the root cause and the edit scope (which paragraph or
  sentence, and what to remove, weaken, condense or make consistent).
- Check cross-section consistency yourself: numbers in the abstract, experiments and conclusion
  must agree with each other and with the evidence; claims need an evidence entry.
- Never recommend adding numbers, citations or results that are not in evidence_whitelist.
- Prefer two to four focused findings over a whole-paper rewrite.
- The summary ends with a line "Acceptance checks:" followed by "- " bullet lines, one verifiable
  check per finding (for example "the conclusion reports the same speedup as the abstract")."""

NON_PROMPT_SUFFIXES = (".png", ".jpg", ".jpeg", ".pdf", ".eps", ".gif", ".sty", ".cls", ".bst")


def is_prompt_file(path, content):
    if path.lower().endswith(NON_PROMPT_SUFFIXES):
        return False
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


DEFAULT_CHECKS = (
    "the paper still compiles and keeps its section structure",
    "no number or citation key outside the evidence whitelist is introduced",
    "every L0 warning of the edited sections is resolved",
)


# Section-level writing guidance (D-02: borrowed idea, self-written text;
# no external code imported).
SECTION_GUIDES = {
    "abstract": (
        "State the problem, the method in one sentence, and the headline results exactly as "
        "recorded in the evidence. Every number must match the body and the conclusion."
    ),
    "introduction": (
        "Motivate the problem, state the contributions as a short list, and make only claims "
        "that the paper supports. Remove or weaken claims that have no evidence entry."
    ),
    "related": (
        "Group prior work by idea, say how this work differs, and avoid repeating the same "
        "point. Cite only keys that are in the bibliography and the citation whitelist."
    ),
    "method": (
        "Define notation before use, describe the procedure so it can be reproduced, and keep "
        "claims about complexity or behaviour consistent with the experiments."
    ),
    "experiments": (
        "Describe setup, baselines and metrics before results; report numbers exactly as in "
        "the evidence, with their settings; do not generalize beyond the measured conditions."
    ),
    "conclusion": (
        "Summarize contributions and results consistently with the abstract and experiments; "
        "state limitations; introduce no new results."
    ),
}
_KINDS = (
    ("intro", "introduction"),
    ("related", "related"),
    ("background", "related"),
    ("method", "method"),
    ("approach", "method"),
    ("experiment", "experiments"),
    ("result", "experiments"),
    ("evaluation", "experiments"),
    ("conclu", "conclusion"),
    ("discussion", "conclusion"),
    ("abstract", "abstract"),
)
_LINK_KINDS = ("introduction", "conclusion")

PATCH_INSTRUCTIONS = """This is a LaTeX paper refined under frozen evidence. The data record adds
findings (located edits with rubric dimensions), acceptance_checks, evidence_whitelist, l0_warnings
and, when enabled, section_guides keyed by visible file path.

- Edit only the visible editable files and stay within the scope the findings describe. The abstract
  lives in the main file; introduction and conclusion are visible so that cross-section statements
  can be kept consistent.
- Use only numbers and citation keys from evidence_whitelist. Never introduce a new number, citation
  key, figure, table or label. Resolve l0_warnings by removing or rewording, not by inventing data.
- Prefer replace with a short, unique old_text. Use write only to rewrite an existing section file.
  Never delete files. Keep the LaTeX compilable and the document structure unchanged.
- Do not mention file names, snapshot identifiers or the optimization framework in the paper text.
- An empty operations list is treated as a failed mutation; propose the smallest justified edit."""

SELF_CRITIQUE = """
Before answering, check each operation against every acceptance check and the evidence whitelist,
and drop any operation that fails a check."""


def section_kind(path: str, main: str = "main.tex") -> str | None:
    if path == main:
        return "abstract"
    stem = path.rsplit("/", 1)[-1].lower()
    return next((kind for key, kind in _KINDS if key in stem), None)


def acceptance_checks(summary: str) -> list:
    """Bullet lines under an 'Acceptance checks' heading of the diagnosis summary."""
    match = re.search(r"(?im)^#*\s*acceptance checks?\s*:?\s*$", summary)
    if not match:
        return []
    checks = []
    for line in summary[match.end():].splitlines():
        if re.match(r"^\s*#", line):
            break
        item = re.sub(r"^\s*(?:[-*]|\d+[.)])\s*", "", line).strip()
        if item:
            checks.append(item)
    return checks



def normalize_diagnosis(config, *, base_dir):
    value = fields(config, dict(components=None, main="main.tex", evidence_chars=12000))
    text(value["main"], "main")
    integer(value["evidence_chars"], "evidence_chars", 0)
    if value["components"] is not None:
        from corsi.orchestration.operator.optimize.targeted_component_mutator import validate_components

        validate_components(value["components"])
    return value


def diagnosis_input(parent, rollout, *, components=None, main="main.tex", evidence_chars=12000):
    """Build the section locations, evidence index and weakest public Train feedback."""
    if components is None:
        if main not in parent.files:
            raise ValueError(f"Parent snapshot lacks {main}")
        paths = [main, *includes(parent.files, main)]
        components = {dimension: list(paths) for dimension in DIMENSIONS}
    visible, omitted = [], []
    for path, content in sorted(parent.files.items()):
        if is_prompt_file(path, content):
            visible.append(path)
        else:
            omitted.append(dict(path=path, bytes=len(content)))
    feedback = []
    for item in rollout.get("items", ()):
        public = item.get("public_feedback")
        if isinstance(public, dict) and "section" in public:
            general = public.get("general") or {}
            weakest = sorted(general.items(), key=lambda entry: entry[1].get("score", 0))[:2]
            feedback.append(
                dict(
                    task_id=item["task_id"],
                    section=public["section"],
                    judge_status=public.get("judge_status"),
                    general_score=public.get("general_score"),
                    l0_warnings=public.get("l0_warnings", []),
                    weakest_dimensions=dict(weakest),
                )
            )
    index = EvidenceIndex.from_files(parent.files)
    return ArtifactDiagnosisInput(
        paths=tuple(visible), components=components, instructions=REVIEW_INSTRUCTIONS,
        acceptance_checks=DEFAULT_CHECKS,
        data=dict(
            section_feedback=feedback,
            evidence_whitelist=index.summary(evidence_chars),
            omitted_files=omitted,
        ),
    )


def normalize_patch(config, *, base_dir):
    value = fields(
        config,
        dict(
            evidence_chars=12000, section_guides=True, self_critique=False,
            max_patch_lines=400, main="main.tex", bib="refs.bib",
        ),
    )
    integer(value["evidence_chars"], "evidence_chars", 0)
    integer(value["max_patch_lines"], "max_patch_lines", 1)
    for key in ("section_guides", "self_critique"):
        if type(value[key]) is not bool:
            raise ValueError(f"{key} must be a boolean")
    for key in ("main", "bib"):
        text(value[key], key)
    return value


def patch_input(
    candidate, diagnosis, *,
    evidence_chars=12000, section_guides=True, self_critique=False, max_patch_lines=400,
    main="main.tex", bib="refs.bib",
):
    """Locate the patch and supply the whitelist, L0 warnings and writing guidance."""
    visible = set(candidate.list_paths())
    located = [
        path for finding in diagnosis.findings for path in finding.paths
        if path in visible and candidate.access(path) == "editable"
    ]
    if not located:
        raise InvalidOperatorOutput(
            "Paper mutation requires findings located on editable files (no whole-paper rewrite)"
        )
    sections = []
    if main in visible:
        files = dict.fromkeys(visible, b"")
        files[main] = candidate.read_bytes(main)
        sections = includes(files, main)
    linked = [path for path in sections if section_kind(path, main) in _LINK_KINDS]
    anchor = [main] if main in visible else []
    paths = tuple(dict.fromkeys([*located, *anchor, *linked]))
    evidence = {
        path: candidate.read_bytes(path)
        for path in visible if path.startswith("evidence/") or path == bib
    }
    index = EvidenceIndex.from_files(evidence)
    bibliography = evidence.get(bib, b"").decode("utf-8", "replace")
    warnings = []
    for path in paths:
        tex = candidate.read_bytes(path).decode("utf-8", "replace")
        warnings.extend(str(v) for v in check_citations(tex, bibliography, index, path))
        warnings.extend(str(v) for v in check_numbers(tex, index, path))
    data = dict(
        findings=[asdict(finding) for finding in diagnosis.findings],
        acceptance_checks=acceptance_checks(diagnosis.summary),
        evidence_whitelist=index.summary(evidence_chars),
        l0_warnings=warnings[:50],
    )
    if section_guides:
        guides = {}
        for path in paths:
            kind = section_kind(path, main)
            if kind in SECTION_GUIDES:
                guides[path] = SECTION_GUIDES[kind]
        data["section_guides"] = guides
    return ArtifactPatchInput(
        paths=paths,
        write_paths=tuple(path for path in paths if path in sections and path != main),
        max_patch_lines=max_patch_lines,
        data=data,
        instructions=PATCH_INSTRUCTIONS + (SELF_CRITIQUE if self_critique else ""),
    )
