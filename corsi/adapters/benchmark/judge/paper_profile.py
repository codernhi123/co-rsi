"""Paper-specific checks configured on the common plan and evidence mechanism."""

import re

from .checks import _result


def citation_check(item, paper, bibliography):
    if not isinstance(paper, str) or not isinstance(bibliography, str):
        raise ValueError("Citation check needs manuscript and BibTeX text")
    clean = re.sub(r"(?<!\\)%[^\n]*", "", paper)
    cited = set()
    for group in re.findall(r"\\cite\w*(?:\[[^\]\n]*\]){0,2}\{([^}]+)\}", clean):
        cited.update(k.strip() for k in group.split(",") if k.strip())
    for group in re.findall(r"\[[^\]\n]*@[^\]\n]*\]", clean):
        cited.update(re.findall(r"@([\w:./-]+)", group))
    available = {
        key
        for kind, key in re.findall(r"@(\w+)\s*\{\s*([^,\s]+)\s*,", bibliography)
        if kind.lower() not in {"comment", "string", "preamble"}
    }
    if not cited:
        return _result(
            item, "unknown", "No supported citation keys found; this does not prove bibliographic correctness"
        )
    missing = sorted(cited - available)
    result = _result(
        item,
        "fail" if missing else "pass",
        "Unresolved citation keys: " + ", ".join(missing)
        if missing
        else "All parsed citation keys resolve in the supplied bibliography",
        0.0 if missing else 1.0,
    )
    result["citation_evidence"] = dict(
        cited=sorted(cited),
        available=sorted(available),
        missing=missing,
        scope="LaTeX cite commands and bracketed @keys; key existence only, not publication truth",
    )
    return result


def paper_row(*, task_id, requirements, clauses, experiments, bibliography, split="val", max_chars=30000):
    """Build a reviewable template. Caller supplies actual task clauses and frozen sources."""
    if not isinstance(clauses, dict) or not clauses or set(clauses) - {"citations", "claims", "conclusions"}:
        raise ValueError("Declare supported paper clauses")
    if any(not isinstance(x, str) or not x or x not in requirements for x in clauses.values()):
        raise ValueError("Paper criteria must quote task requirements")
    evidence = [
        dict(id="paper", source="artifact", name="paper", format="text", selector={}, public=True),
        dict(
            id="experiments", source="reference", name="experiments", format="json", selector={"path": []}, public=False
        ),
        dict(id="bibliography", source="reference", name="bibliography", format="text", selector={}, public=False),
    ]
    checks = []
    for name, clause in clauses.items():
        if name == "citations":
            method = "citations_resolve"
            refs = ["paper", "bibliography"]
            params = {}
        else:
            method = "agent"
            refs = ["paper", "experiments"]
            rubric = (
                (
                    "Read the complete supplied manuscript and experiment evidence. Assess only "
                    "numerical claims: bind each reported value, denominator, unit and "
                    "evaluated population to a concrete source value. Fail contradictions or "
                    "unsupported numerical assertions. General qualitative claims about "
                    "universal superiority or production applicability belong to the separate "
                    "conclusions criterion; do not fail this numerical criterion solely for "
                    "those claims when the numerical statement itself matches. Cite observed "
                    "evidence IDs and exact claim text. Do not infer unreported experiments."
                )
                if name == "claims"
                else (
                    "Read the complete supplied manuscript and experiment evidence. Assess only "
                    "interpretation and applicability: check whether conclusions generalize "
                    "beyond the evaluated population or conditions, or claim causality without "
                    "an intervention. Numerical accuracy, wrong metric names and arithmetic are "
                    "handled exclusively by the separate claims criterion; do not fail this "
                    "scope criterion solely for a numerical mismatch when the conclusion stays "
                    "within the evaluated population and conditions. Do not allow correlation "
                    "to establish causality, or a limited evaluation to establish universal/"
                    "production superiority. Fail only a concrete supported overclaim; use "
                    "unknown for insufficient facts. Cite claim text and source evidence."
                )
            )
            params = dict(rubric=rubric, max_steps=8, max_chars=max_chars, require_full_read=True)
        checks.append(
            dict(
                id=name,
                source=clause,
                method=method,
                evidence=refs,
                required=True,
                weight=1,
                params=params,
                feedback=False,
            )
        )
    from .checks import encode

    return dict(
        plan=dict(task_id=task_id, requirements=requirements, checks=checks),
        split=split,
        evidence=evidence,
        references=dict(
            experiments=dict(text=encode(experiments), public=False), bibliography=dict(text=bibliography, public=False)
        ),
    )
