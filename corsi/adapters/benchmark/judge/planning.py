"""Reviewable standards workflow; emits manifests consumed by ConfiguredBenchmark."""

from .checks import EvaluationPlan, digest, encode, propose_plan
from .evidence import validate_source


def validate_rows(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected nonempty task manifest")
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"plan", "split", "evidence", "references"}:
            raise ValueError("Each task declares plan, split, evidence and references")
        plan = EvaluationPlan.create(row["plan"])
        task_id = plan.config["task_id"]
        if task_id in seen or row["split"] not in {"train", "val", "test"}:
            raise ValueError("Task identities must be unique across valid splits")
        seen.add(task_id)
        if not isinstance(row["references"], dict):
            raise ValueError("References must be a mapping")
        for name, ref in row["references"].items():
            if not isinstance(name, str) or not isinstance(ref, dict):
                raise ValueError("References need text and explicit visibility")
            if set(ref) != {"text", "public"} or not isinstance(ref["text"], str):
                raise ValueError("References need text and explicit visibility")
            if not isinstance(ref["public"], bool):
                raise ValueError("References need text and explicit visibility")
        if not isinstance(row["evidence"], list) or not row["evidence"]:
            raise ValueError("Evidence sources required")
        ids = set()
        for source in row["evidence"]:
            validate_source(source)
            if source["id"] in ids:
                raise ValueError("Duplicate evidence source")
            ids.add(source["id"])
            if source["source"] == "reference":
                ref = row["references"].get(source["name"])
                if ref is None or source["public"] and not ref["public"]:
                    raise ValueError("Reference missing or illegally exposed")
        for check in plan.config["checks"]:
            if not set(check["evidence"]) <= ids:
                raise ValueError("Check references undeclared evidence")
    return rows


def draft(rows, *, provenance="configured", usage=None):
    rows = validate_rows(rows)
    import json

    rows = json.loads(encode(rows))
    return dict(
        schema="judge.standard-draft.v1",
        rows=rows,
        digest=digest(rows),
        provenance=provenance,
        usage=usage,
        coverage_review=[coverage_review(row) for row in rows],
        review_notes=[
            "Confirm requirements coverage, ambiguous terms, thresholds, evidence scope and feedback permissions."
        ],
    )


def propose(client, *, task_id, requirements, evidence, references, split, timeout=60):
    for source in evidence:
        validate_source(source)
    result = propose_plan(
        client, task_id=task_id, requirements=requirements, evidence_ids=[s["id"] for s in evidence], timeout=timeout
    )
    if result["status"] != "ok":
        return dict(status="error", error=result["error"], usage=result["usage"], draft=None)
    row = dict(plan=result["proposal"], split=split, evidence=evidence, references=references)
    return dict(
        status="ok",
        error=None,
        usage=result["usage"],
        draft=draft([row], provenance="model_proposal", usage=result["usage"]),
    )


def confirm(value, *, reviewer, expected_digest, resolutions=None):
    if not isinstance(value, dict) or value.get("schema") != "judge.standard-draft.v1":
        raise ValueError("Review a standards draft")
    rows = validate_rows(value["rows"])
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise ValueError("Reviewer identity required")
    if digest(rows) != expected_digest or value["digest"] != expected_digest:
        raise ValueError("Draft changed since review")
    findings = []
    for row in rows:
        r = coverage_review(row)
        findings.extend(
            f"{r['task_id']}:{i['id']}" for i in r["items"] if i["coverage"] != "full_literal" or i["ambiguities"]
        )
    resolutions = {} if resolutions is None else resolutions
    if not isinstance(resolutions, dict) or any(
        not isinstance(resolutions.get(key), str) or not resolutions[key].strip() for key in findings
    ):
        raise ValueError(
            "Resolve uncovered/partial or ambiguous requirements before confirmation: " + ", ".join(findings)
        )
    # Explicit caller attestation, not authentication or automatic semantic approval.
    return dict(
        schema="judge.confirmed-manifest.v1",
        rows=rows,
        review=dict(
            reviewer=reviewer, draft_digest=expected_digest, provenance=value["provenance"], resolutions=resolutions
        ),
        digest=digest(rows),
    )


def unpack(value):
    if isinstance(value, list):
        return validate_rows(value), dict(source="explicit_legacy_configuration")
    if (
        not isinstance(value, dict)
        or set(value) != {"schema", "rows", "review", "digest"}
        or value["schema"] != "judge.confirmed-manifest.v1"
    ):
        raise ValueError("Only confirmed manifest bundles can execute; draft requires review")
    rows = validate_rows(value["rows"])
    review = value["review"]
    if not isinstance(review, dict) or not {"reviewer", "draft_digest", "provenance"} <= set(review):
        raise ValueError("Missing standards review")
    if set(review) - {"reviewer", "draft_digest", "provenance", "resolutions"} or not isinstance(
        review["reviewer"], str
    ):
        raise ValueError("Missing standards review")
    if not review["reviewer"].strip():
        raise ValueError("Missing standards review")
    if digest(rows) != value["digest"] or review["draft_digest"] != value["digest"]:
        raise ValueError("Confirmed manifest changed")
    return rows, review


def main():
    import argparse
    import json
    from pathlib import Path

    from .checks import strict_json
    from .client import OpenAICompatJudge

    p = argparse.ArgumentParser(description="Draft/propose/confirm standards; never auto-activate model proposals")
    p.add_argument("operation", choices=["draft", "propose", "confirm", "template"])
    p.add_argument("--input", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--reviewer")
    p.add_argument("--digest")
    p.add_argument("--model")
    p.add_argument("--resolutions")
    a = p.parse_args()
    value = strict_json(Path(a.input).read_text())
    if a.operation == "template":
        result = task_template(**value)
    elif a.operation == "draft":
        result = draft(value)
    elif a.operation == "confirm":
        result = confirm(
            value,
            reviewer=a.reviewer,
            expected_digest=a.digest,
            resolutions=strict_json(Path(a.resolutions).read_text()) if a.resolutions else None,
        )
    else:
        if not a.model:
            p.error("--model is required for proposal")
        client = OpenAICompatJudge(a.model, temperature=0, max_tokens=8000, transport_retries=0)
        result = propose(client, **value)
        if result["status"] == "ok":
            result = result["draft"]
    with Path(a.output).open("x") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)


def coverage_review(row):
    """Literal source audit; deliberately does not certify semantic completeness."""
    import re

    requirements = row["plan"]["requirements"]
    checks = row["plan"]["checks"]
    items = []
    for match in re.finditer(r"[^\n。！？.!?;；]+[。！？.!?;；]?", requirements):
        text = match.group().strip()
        if not text:
            continue
        linked = [c["id"] for c in checks if text in c["source"] or c["source"] in text]
        full = [c["id"] for c in checks if text in c["source"]]
        ambiguous = [
            word
            for word in ("适当", "尽量", "较好", "合理", "高质量", "reasonable", "high quality", "fast", "as needed")
            if word in text.lower()
        ]
        items.append(
            dict(
                id="requirement-" + str(len(items) + 1),
                text=text,
                start=match.start(),
                end=match.end(),
                checks=linked,
                coverage="full_literal" if full else "partial_literal" if linked else "unmapped",
                ambiguities=ambiguous,
            )
        )
    return dict(task_id=row["plan"]["task_id"], items=items, semantic_coverage_verified=False)


def revise(value, rows):
    """A standards change creates a new draft; never mutates a frozen manifest."""
    previous, _ = unpack(value)
    out = draft(rows, provenance="revision:" + digest(previous))
    return out


def task_template(
    *,
    kind,
    task_id,
    requirements,
    clause,
    evidence,
    references,
    split="val",
    rubric=None,
    absolute_tolerance=0,
    relative_tolerance=0,
):
    """Explicit task-owned standards with reusable numeric/grounding shapes."""
    if not isinstance(clause, str) or not clause or clause not in requirements:
        raise ValueError("Template clause must quote requirements")
    if kind == "numeric_consistency":
        if len(evidence) != 2:
            raise ValueError("Numeric template requires two sources")
        method = "number_close"
        params = dict(absolute_tolerance=absolute_tolerance, relative_tolerance=relative_tolerance)
    elif kind == "source_grounding":
        if not isinstance(rubric, str) or not rubric.strip():
            raise ValueError("Explicit grounding rubric required")
        method = "agent"
        params = dict(rubric=rubric, max_steps=8, max_chars=30000, require_full_read=True)
    else:
        raise ValueError("Unknown task template")
    row = dict(
        plan=dict(
            task_id=task_id,
            requirements=requirements,
            checks=[
                dict(
                    id=kind,
                    source=clause,
                    method=method,
                    evidence=[e["id"] for e in evidence],
                    required=True,
                    weight=1,
                    params=params,
                    feedback=False,
                )
            ],
        ),
        split=split,
        evidence=evidence,
        references=references,
    )
    return draft([row], provenance="template:" + kind)


if __name__ == "__main__":
    main()
