# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Replay labeled examples through production extraction and checks before freezing a plan."""

import base64
import hashlib
from collections import Counter

from .checks import EvaluationPlan, digest, evaluate
from .evidence import MAX_BYTES, collect

EXPECTED = {"positive": "pass", "negative": "fail", "equivalent": "pass"}


def _bytes(value):
    if isinstance(value, str):
        data = value.encode()
    elif isinstance(value, dict) and set(value) == {"base64"} and isinstance(value.get("base64"), str):
        data = base64.b64decode(value.get("base64"), validate=True)
    else:
        raise ValueError("Expected UTF-8 text or a base64 object")
    if len(data) > MAX_BYTES:
        raise ValueError("Validation evidence exceeds size limit")
    return data


def _replay(row, check, evidence, client):
    keys = set(check.get("evidence"))
    if not isinstance(evidence, dict) or not set(evidence) <= keys:
        raise ValueError("Invalid validation evidence keys")
    sources = [spec for spec in row.get("evidence") if spec.get("id") in keys]
    inputs = {key: _bytes(value) for key, value in evidence.items()}
    hashes = {key: hashlib.sha256(value).hexdigest() for key, value in inputs.items()}
    plan = EvaluationPlan.create(dict(row.get("plan"), checks=[check]))

    def read(spec):
        key = spec.get("id")
        if key not in inputs:
            raise KeyError(key)
        return inputs.get(key)

    result = evaluate(plan, collect(sources, read), client=client)
    return result.get("checks")[0].get("status"), digest(hashes), result.get("usage")


def _outcome(kind, status):
    if status in {"unknown", "error"}:
        return status
    if status == EXPECTED.get(kind):
        return "correct"
    return "false_accept" if status == "pass" else "false_reject"


def verify_checks(row, cases, *, client=None):
    """Require distinct positive, negative and equivalent inputs per check, retaining only digests."""
    checks = {item.get("id"): item for item in row.get("plan").get("checks")}
    if not isinstance(cases, dict) or set(cases) != set(checks):
        raise ValueError("Validation cases must cover exactly the declared checks")
    reports = {}
    for key, check in checks.items():
        suite = cases.get(key)
        if not isinstance(suite, dict) or set(suite) != set(EXPECTED):
            raise ValueError(f"{key} needs positive, negative and equivalent examples")
        observations, seen = [], set()
        for kind, expected in EXPECTED.items():
            samples = suite.get(kind)
            if not isinstance(samples, list) or not samples:
                raise ValueError(f"Missing {kind} examples for {key}")
            for sample in samples:
                status, fingerprint, usage = _replay(row, check, sample, client)
                if fingerprint in seen:
                    raise ValueError(f"Repeated validation input for {key}")
                seen.add(fingerprint)
                observations.append(
                    dict(
                        kind=kind,
                        expected=expected,
                        actual=status,
                        input_digest=fingerprint,
                        outcome=_outcome(kind, status),
                        usage=usage,
                    )
                )
        counts = Counter(item.get("outcome") for item in observations)
        reports[key] = dict(
            passed=counts.get("correct", 0) == len(observations), counts=dict(counts), observations=observations
        )
    return dict(passed=all(report.get("passed") for report in reports.values()), checks=reports)
