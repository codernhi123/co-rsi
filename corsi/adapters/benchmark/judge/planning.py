# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reviewable standards workflow; emits manifests consumed by ConfiguredBenchmark."""

from .checks import EvaluationPlan, digest, encode, propose_plan
from .evidence import validate_source
from .probe_registry import PROBES


def index_tasks(tasks):
    """Index prepared tasks without collapsing duplicate task identities."""
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("Expected nonempty prepared tasks")
    indexed = {}
    for task in tasks:
        key = task.get("task_id") if isinstance(task, dict) else None
        if not isinstance(key, str) or not key.strip() or key in indexed:
            raise ValueError("Invalid or duplicate prepared task identity")
        indexed[key] = task
    return indexed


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
            if not isinstance(name, str) or not isinstance(ref, dict) or set(ref) != {"text", "public"}:
                raise ValueError("References need text and explicit visibility")
            if not isinstance(ref.get("text"), str) or not isinstance(ref.get("public"), bool):
                raise ValueError("References need text and explicit visibility")
        evidence = row.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            raise ValueError("Evidence sources required")
        formats = {}
        for source in evidence:
            validate_source(source)
            source_id = source.get("id")
            if source_id in formats:
                raise ValueError("Duplicate evidence source")
            formats[source_id] = source.get("format")
            if source["source"] == "reference":
                ref = row["references"].get(source["name"])
                if ref is None or source["public"] and not ref["public"]:
                    raise ValueError("Reference missing or illegally exposed")
        for check in plan.config.get("checks"):
            refs = check.get("evidence")
            if not set(refs) <= formats.keys():
                raise ValueError("Check references undeclared evidence")
            inputs = tuple(formats.get(key) for key in refs)
            probe = PROBES.get(check.get("method"))
            if probe and inputs not in probe.formats:
                raise ValueError("Probe evidence formats do not match the registered method")
            if not probe and "raw_bytes" in inputs:
                raise ValueError("Binary input requires a declared probe")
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
    for rev in (coverage_review(row) for row in rows):
        for item in rev.get("items") or ():
            if item.get("coverage") != "full_literal" or item.get("ambiguities"):
                findings.append(f"{rev.get('task_id')}:{item.get('id')}")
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
    allowed_rev_keys = {"reviewer", "draft_digest", "provenance", "resolutions"}
    if not isinstance(review, dict) or not {"reviewer", "draft_digest", "provenance"} <= set(review):
        raise ValueError("Missing standards review")
    reviewer_val = review.get("reviewer")
    if set(review) - allowed_rev_keys or not isinstance(reviewer_val, str) or not reviewer_val.strip():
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
    p.add_argument("operation", choices=["draft", "propose", "confirm", "template", "batch", "freeze-batch"])
    p.add_argument("--input", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--reviewer")
    p.add_argument("--digest")
    p.add_argument("--model")
    p.add_argument("--resolutions")
    p.add_argument("--require-validation", action="store_true")
    a = p.parse_args()
    value = strict_json(Path(a.input).read_text())
    if a.operation == "batch":
        from .reward_batch import prepare_batch

        result = prepare_batch(value.get("tasks"), value.get("matches"), cases=value.get("cases"))
    elif a.operation == "freeze-batch":
        from .reward_batch import freeze_batch

        result = freeze_batch(
            value,
            reviewer=a.reviewer,
            expected_id=a.digest,
            require_validation=a.require_validation,
            resolutions=strict_json(Path(a.resolutions).read_text()) if a.resolutions else None,
        )
    elif a.operation == "template":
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


_COLLATERAL_METHODS = {"workspace_collateral_guard"}


def _enforce_public_feedback_permissions(checks, evidence_specs, *, allow_public_feedback):
    public_ids = {spec.get("id") for spec in evidence_specs if spec.get("public") is True}
    sanitized = []
    for item in checks:
        refs = set(item.get("evidence") or ())
        can_expose = bool(allow_public_feedback) and bool(refs) and (refs <= public_ids)
        sanitized.append(dict(item, feedback=bool(item.get("feedback", True)) and can_expose))
    return sanitized


def _filter_noop_trivial_checks(plan_cfg, evidence_specs, initial_reader):
    from .checks import evaluate
    from .evidence import collect

    initial_ev = collect(evidence_specs, initial_reader)
    plan_obj = EvaluationPlan.create(plan_cfg)
    init_report = evaluate(plan_obj, initial_ev, client=None, timeout=15)
    status_by_id = {r.get("criterion_id"): r.get("status") for r in (init_report.get("checks") or ())}
    kept = []
    dropped = []
    for chk in plan_cfg.get("checks") or ():
        cid = chk.get("id")
        is_collateral = chk.get("method") in _COLLATERAL_METHODS
        if not is_collateral and status_by_id.get(cid) == "pass":
            dropped.append(cid)
        else:
            kept.append(chk)
    return dict(plan_cfg, checks=kept), dropped


def propose_self_supervised(
    client,
    *,
    task_id,
    requirements,
    evidence,
    references,
    split,
    file_paths=(),
    false_kill_lessons_path=None,
    allow_public_feedback=True,
    initial_evidence_reader=None,
    use_paradigm_priors=True,
    timeout=60,
):
    """Propose self-supervised checks (with optional paradigm priors), public feedback gating, and no-op filtering."""
    if not isinstance(use_paradigm_priors, bool):
        raise ValueError("use_paradigm_priors must be a boolean")
    for source in evidence:
        validate_source(source)
    guidance = None
    if use_paradigm_priors:
        from .paradigm_cards import render_paradigm_guidance_for_compiler

        guidance = render_paradigm_guidance_for_compiler(
            requirements,
            file_paths,
            false_kill_lessons_path=false_kill_lessons_path,
        )
    else:
        from .paradigm_cards import render_false_kill_lessons

        fmt_pairs = ", ".join(f"{src.get('id')}:{src.get('format')}" for src in evidence)
        guidance = (
            f"Declared evidence formats: [{fmt_pairs}]. "
            "Note: method 'contains' only supports format='text'; for format='json' evidence use 'llm' "
            "or 'json_state_confirmation_guard'."
        )
        lessons_block = render_false_kill_lessons(false_kill_lessons_path, matched_ids=None)
        if lessons_block:
            guidance = f"{guidance}\n\n{lessons_block}"
    ev_ids = [s.get("id") for s in evidence]
    result = propose_plan(
        client,
        task_id=task_id,
        requirements=requirements,
        evidence_ids=ev_ids,
        timeout=timeout,
        paradigm_guidance=guidance,
        allow_public_feedback=allow_public_feedback,
    )
    if result.get("status") != "ok":
        return dict(
            status="error",
            error=result.get("error"),
            usage=result.get("usage"),
            draft=None,
            dropped_noop_checks=[],
        )
    proposal = dict(result.get("proposal") or {})
    checked_items = _enforce_public_feedback_permissions(
        proposal.get("checks") or (),
        evidence,
        allow_public_feedback=allow_public_feedback,
    )
    proposal = dict(proposal, checks=checked_items)
    dropped = []
    if initial_evidence_reader is not None:
        proposal, dropped = _filter_noop_trivial_checks(proposal, evidence, initial_evidence_reader)
    if not proposal.get("checks"):
        return dict(
            status="needs_rebuild",
            error="All proposed checks passed vacuously on initial empty state",
            usage=result.get("usage"),
            draft=None,
            dropped_noop_checks=dropped,
        )
    row = dict(plan=proposal, split=split, evidence=evidence, references=references)
    provenance = "paradigm_self_supervised" if use_paradigm_priors else "no_prior_self_supervised"
    return dict(
        status="ok",
        error=None,
        usage=result.get("usage"),
        draft=draft([row], provenance=provenance, usage=result.get("usage")),
        dropped_noop_checks=dropped,
    )


if __name__ == "__main__":
    main()
