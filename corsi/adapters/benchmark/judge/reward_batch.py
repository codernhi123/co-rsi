# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate task-card matches and freeze a reviewed batch for ConfiguredBenchmark."""

from copy import deepcopy

from .checks import digest
from .planning import confirm, draft, validate_rows
from .validation_cases import verify_checks


def _validate_match(task, match, *, use_paradigm_priors=True):
    if not isinstance(match, dict):
        raise ValueError("Invalid match")
    row = deepcopy(match.get("row"))
    validate_rows([row])
    if row.get("plan").get("task_id") != task.get("task_id") or row.get("split") != task.get("split"):
        raise ValueError("Task or split mismatch")
    public = {source.get("id") for source in row.get("evidence") if source.get("public")}
    for check in row.get("plan").get("checks"):
        if check.get("feedback") and not set(check.get("evidence")) <= public:
            raise ValueError("Feedback requires public evidence")
    raw_cards = match.get("cards")
    versions = {} if (not use_paradigm_priors and raw_cards is None) else raw_cards
    if not isinstance(versions, dict) or (use_paradigm_priors and not versions):
        raise ValueError("Expected matched card versions")
    if not use_paradigm_priors and versions:
        raise ValueError("Unexpected card versions when use_paradigm_priors is False")
    for name, version in versions.items():
        if not all(isinstance(s, str) and s.strip() for s in (name, version)):
            raise ValueError("Invalid card identity")
    return row, deepcopy(versions)


def prepare_batch(tasks, matches, *, cases=None, client=None, use_paradigm_priors=True):
    """Join by task id. Each match supplies a compiled row and optional versioned card references."""
    if not isinstance(use_paradigm_priors, bool):
        raise ValueError("use_paradigm_priors must be a boolean")
    if not isinstance(matches, dict) or not isinstance(tasks, list) or not tasks:
        raise ValueError("Expected a nonempty task list and a match mapping")
    rows, errors, cards = [], [], {}
    seen = set()
    for index, task in enumerate(tasks):
        key = task.get("task_id") if isinstance(task, dict) else None
        if not isinstance(key, str) or not key or key in seen:
            errors.append(f"Task {index}: missing or duplicate ID")
            continue
        seen.add(key)
        try:
            if key not in matches:
                raise ValueError("Missing match")
            row, cards[key] = _validate_match(task, matches.get(key), use_paradigm_priors=use_paradigm_priors)
            rows.append(row)
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            errors.append(f"{key}: {exc}")
    if set(matches) - seen:
        errors.append("Matches contain unknown tasks")
    if errors:
        raise ValueError("\n".join(errors))
    batch = {"cards": cards, "use_paradigm_priors": use_paradigm_priors}
    if cases is not None:
        if not isinstance(cases, dict) or set(cases) != seen:
            raise ValueError("Cases must cover exactly the batch tasks")
        reports = {}
        for row in rows:
            task_id = row.get("plan").get("task_id")
            reports[task_id] = verify_checks(row, cases.get(task_id), client=client)
        batch["validation"] = reports
    identity = _identity(rows, cards, batch.get("validation"), use_paradigm_priors=use_paradigm_priors)
    prov = _provenance(cards, batch.get("validation"), use_paradigm_priors=use_paradigm_priors)
    batch.update(draft=draft(rows, provenance=prov), batch_id=identity)
    return batch


def _identity(rows, cards, validation, *, use_paradigm_priors=True):
    base = [rows, cards] if use_paradigm_priors else [rows, cards, "no_prior"]
    return digest(base if validation is None else [*base, validation])


def _provenance(cards, validation, *, use_paradigm_priors=True):
    prefix = "matched:" if use_paradigm_priors else "no_prior:"
    source = prefix + digest(cards)
    return source if validation is None else source + ":verified:" + digest(validation)


def freeze_batch(batch, *, expected_id, reviewer, resolutions=None, require_validation=False):
    """Require explicit approval of the exact task set and card versions."""
    if not isinstance(batch, dict) or not isinstance(batch.get("draft"), dict):
        raise ValueError("Expected a reviewed batch")
    proposal = batch.get("draft")
    cards = batch.get("cards")
    use_priors = batch.get("use_paradigm_priors", True)
    if not isinstance(use_priors, bool) or not isinstance(cards, dict) or not isinstance(proposal.get("rows"), list):
        raise ValueError("Incomplete reviewed batch")
    if not use_priors and any(not isinstance(val, dict) or bool(val) for val in cards.values()):
        raise ValueError("Unexpected card versions when use_paradigm_priors is False")
    validation = batch.get("validation")
    actual_id = _identity(proposal.get("rows"), cards, validation, use_paradigm_priors=use_priors)
    if actual_id != expected_id or batch.get("batch_id") != expected_id:
        raise ValueError("Batch changed since review")
    if proposal.get("provenance") != _provenance(cards, validation, use_paradigm_priors=use_priors):
        raise ValueError("Match provenance changed")
    if require_validation and validation is None:
        raise ValueError("Validation cases required")
    if validation is not None:
        if not isinstance(validation, dict) or set(validation) != set(cards):
            raise ValueError("Incomplete validation reports")
        if any(report.get("passed") is not True for report in validation.values()):
            raise ValueError("Check validation failed")
    return confirm(
        deepcopy(proposal), reviewer=reviewer, expected_digest=digest(proposal.get("rows")), resolutions=resolutions
    )
