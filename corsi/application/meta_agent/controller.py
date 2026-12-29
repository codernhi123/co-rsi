"""Single-experiment monitor with an append-only repair experience journal."""

import copy
import hashlib
import json
import math
import time
from pathlib import Path

from filelock import FileLock

from corsi.application import hotfix
from corsi.substrate.storage._archive_storage import durable_publish, encode_json, read_regular
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

from .observation import observe
from .policy import PROMPT_PARAMETER, at, canonical_patch, check_patch, validate_policy


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def configuration(value):
    if not isinstance(value, dict):
        raise ValueError("Meta agent configuration must be a mapping")
    value = copy.deepcopy(value)
    allowed = {
        "allow",
        "metric",
        "direction",
        "min_improvement",
        "interval",
        "stall_seconds",
        "plateau_rounds",
        "observe_rounds",
        "queued_seconds",
        "diagnosis",
    }
    if set(value) - allowed:
        raise ValueError("Unknown meta agent setting")
    validate_policy(value.get("allow"))
    if not isinstance(value.get("metric"), str) or not value["metric"]:
        raise ValueError("Explicit observation metric is required")
    if value.get("direction") not in {"maximize", "minimize"}:
        raise ValueError("Explicit metric direction is required")
    defaults = dict(
        interval=300, stall_seconds=1800, plateau_rounds=5, observe_rounds=3, queued_seconds=1800, min_improvement=0
    )
    for key, default in defaults.items():
        item = value.setdefault(key, default)
        if type(item) not in (int, float) or not math.isfinite(item) or item < 0:
            raise ValueError(f"Invalid {key}")
        if key != "min_improvement" and item <= 0:
            raise ValueError(f"{key} must be positive")
        if key.endswith("rounds") and type(item) is not int:
            raise ValueError("Round windows must be integers")
    return value


class Monitor:
    """tick serializes diagnosis and repair; it never owns or restarts the experiment.

    read/diagnose injection supports deterministic acceptance tests. Production uses
    committed observation and a separately supervised, metered Worker diagnosis.
    """

    def __init__(self, run, directory, config, *, read=observe, diagnose=None, submit=hotfix.submit):
        self.run = Path(run).resolve()
        workspace_path = Path(directory).absolute()
        if any(p.is_symlink() for p in (workspace_path, *workspace_path.parents)):
            raise ValueError("Meta agent directory cannot use symlinks")
        self.directory = workspace_path.resolve()
        actual, identity = hotfix.locate(self.run)
        if self.directory.is_relative_to(actual) or actual.is_relative_to(self.directory):
            raise ValueError("Meta agent storage must be separate from the experiment")
        if any(p.is_symlink() for p in (self.directory, *self.directory.parents)):
            raise ValueError("Meta agent directory cannot use symlinks")
        self.config = configuration(config)
        if PROMPT_PARAMETER in self.config["allow"] and identity["config"]["orchestrator"].get("use") != "default":
            raise ValueError("Prompt repair currently requires the default serial orchestrator")
        self.read, self.diagnose, self.submit = read, diagnose, submit
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)

    def status(self):
        with FileLock(self.directory / "monitor.lock"):
            return self._load()[0]

    def _load(self):
        paths = sorted(self.directory.glob("event-*.json"))
        state = {}
        for index, path in enumerate(paths, 1):
            event = json.loads(read_regular(self.directory, path.name))
            if event["sequence"] != index:
                raise ValueError("Meta agent experience sequence is incomplete")
            state = event["state"]
        return state, len(paths)

    def tick(self, *, now=None):
        now = time.time() if now is None else now
        actual, identity = hotfix.locate(self.run)
        root = hotfix.control_directory(actual)
        root.mkdir(exist_ok=True)
        with FileLock(root / "control.lock"):
            owner = root / "meta-agent-owner.json"
            binding = dict(run_id=identity["run_id"], workspace=str(self.directory))
            if owner.exists() and json.loads(read_regular(root, owner.name)) != binding:
                raise ValueError("This experiment already has another meta agent workspace")
            durable_publish(owner, encode_json(binding))
        with FileLock(self.directory / "monitor.lock", timeout=0):
            state, sequence = self._load()
            read_error = None
            try:
                observation = self.read(self.run, self.config["metric"], now)
            except (OSError, ValueError, RuntimeError) as exc:
                read_error = type(exc).__name__ + ": " + str(exc)[:1000]
                observation = dict(
                    run_id=identity["run_id"],
                    cursor=state.get("cursor", 0),
                    failures=state.get("seen", []),
                    uncertain=True,
                )
            if state and state["run_id"] != observation["run_id"]:
                raise ValueError("Meta agent workspace belongs to another run")
            if state and state["config_digest"] != digest(self.config):
                raise ValueError("Monitoring policy changed; use a new experience directory")
            if not state:
                state = dict(
                    run_id=observation["run_id"],
                    config_digest=digest(self.config),
                    cursor=observation["cursor"],
                    progressed_at=now,
                    seen=list(observation["failures"]),
                    pending=None,
                )

            def record(kind, **data):
                nonlocal sequence
                sequence += 1
                state["status"] = kind
                state["message"] = data.get("reason", "")
                state["observed_revision"] = observation.get("revision", state.get("observed_revision", 0))
                event = dict(sequence=sequence, time=now, kind=kind, data=data, state=copy.deepcopy(state))
                clean = redact_text(json.dumps(event, allow_nan=False), secrets_from(event))
                durable_publish(self.directory / f"event-{sequence:08d}.json", clean.encode())
                return json.loads(clean)["state"]

            if observation["cursor"] != state["cursor"]:
                state.update(cursor=observation["cursor"], progressed_at=now)
            if observation["uncertain"]:
                return record("evidence_unavailable", reason=read_error or "Incomplete committed evidence")
            experience = []
            for path in sorted(self.directory.glob("event-*.json"))[-20:]:
                event = json.loads(read_regular(self.directory, path.name))
                if event["kind"] in {"proposal", "improved", "regressed", "inconclusive", "diagnosis_failed"}:
                    experience.append(dict(kind=event["kind"], data=event["data"]))
            observation["recent_experience"] = experience[-6:]
            pending = state.get("pending")
            if pending:
                matching = next((r for r in observation["requests"] if r["reason"] == pending["reason"]), None)
                if matching is None and pending.get("revision"):
                    return record("submission_uncertain")
                if matching is None and observation["revision"] != pending["base_revision"]:
                    state["pending"] = None
                    return record("conflict")
                if observation["terminal"]:
                    state["pending"] = None
                    return record("inconclusive", reason="experiment_terminated")
                if matching is None:
                    return self._submit(pending, record)
                if digest(matching["changes"]) != pending["changes_digest"]:
                    return record("submission_uncertain", reason="request_content_mismatch")
                pending["revision"] = matching["revision"]
                if observation["revision"] != matching["revision"]:
                    state["external_waiting"] = observation["revision"]
                    state["pending"] = None
                    return record("inconclusive", reason="manual_revision")
                pins = [p for p in observation["pins"] if matching["revision"] in p["revisions"]]
                if not pins:
                    stalled = now - pending["created_at"] >= self.config["queued_seconds"]
                    kind = "queued_stalled" if stalled else "queued"
                    return record(kind, revision=matching["revision"])
                if "applied_after" not in pending:
                    # Count only completions observed after adoption, conservatively excluding in-flight history.
                    pending["applied_after"] = max(observation["rounds"], default=0)
                    pending["evaluation_start"] = now
                    return record("applied", pins=pins)
                new_failures = set(observation["failures"]) - set(state["seen"])
                # An old round may finish after diagnosis/publication. Its failures
                # cannot assess a patch that it never adopted; unknown ownership blocks.
                revisions_by_failure = observation.get("failure_revisions", {})
                relevant_failures = set()
                for key in new_failures:
                    revisions = revisions_by_failure.get(key)
                    if revisions is None or matching["revision"] in revisions:
                        relevant_failures.add(key)
                new_failures = relevant_failures
                state["seen"] = list(observation["failures"])
                if new_failures or observation["overdue"]:
                    pending["blocked"] = True
                    state["seen"] = list(observation["failures"])
                    return record("repair_blocked", failures=sorted(new_failures))
                if pending.get("blocked"):
                    return record("repair_blocked")
                points = [p for p in observation["scores"] if p["round"] > pending["applied_after"]]
                if len(points) < self.config["observe_rounds"]:
                    return record("observing")
                values = [p["score"] for p in points[: self.config["observe_rounds"]]]
                old = pending["baseline"]
                outcome = "inconclusive"
                if old is not None:
                    delta = (sum(values) / len(values) - old) * (1 if self.config["direction"] == "maximize" else -1)
                    threshold = self.config["min_improvement"]
                    outcome = "improved" if delta > threshold else "regressed" if delta < -threshold else "inconclusive"
                state["pending"] = None
                state["last_window"] = max(p["round"] for p in points)
                return record(outcome, points=points, baseline=old, causal_proof=False)
            if not observation["terminal"] and observation["revision"]:
                latest = observation["revision"]
                if latest != state.get("observed_revision", 0):
                    state["external_waiting"] = latest
                adopted = any(latest in pin["revisions"] for pin in observation["pins"])
                if not adopted:
                    state["external_waiting"] = latest
                    return record("external_revision_queued")
                if state.get("external_waiting") == latest:
                    state.pop("external_waiting")
                    state["external_after"] = max(observation["rounds"], default=0)
                if "external_after" in state:
                    completed = [r for r in observation["rounds"] if r > state["external_after"]]
                    if len(completed) < self.config["observe_rounds"]:
                        return record("external_observing")
                    state.pop("external_after")
            if observation["terminal"]:
                if not state.get("terminal_diagnosed"):
                    state["terminal_diagnosed"] = True
                    record("terminal_diagnosing")
                    try:
                        if self.diagnose is None:
                            from .diagnosis import diagnose

                            proposal = diagnose(
                                self.directory / "diagnoses" / "terminal", self.config, observation, "terminal"
                            )
                        else:
                            proposal = self.diagnose(observation, "terminal")
                        record("terminal_diagnosis", proposal=proposal, action="not_submitted")
                    except Exception as exc:
                        record("terminal_diagnosis_failed", error=type(exc).__name__, reason=str(exc)[:2000])
                return record("terminal", action="diagnosis_only_no_restart")
            new_failures = set(observation["failures"]) - set(state["seen"])
            trigger = None
            if new_failures:
                trigger = "exception"
            elif observation["overdue"]:
                trigger = "overdue"
            elif not observation["active"] and now - state["progressed_at"] >= self.config["stall_seconds"]:
                trigger = "stalled"
            points = observation["scores"][-(self.config["plateau_rounds"] + 1):]
            if not trigger and len(points) > self.config["plateau_rounds"]:
                direction = 1 if self.config["direction"] == "maximize" else -1
                gain = max((p["score"] - points[0]["score"]) * direction for p in points[1:])
                if gain <= self.config["min_improvement"] and points[-1]["round"] > state.get("last_window", -1):
                    trigger = "plateau"
            if not trigger:
                return record("healthy")
            key = digest(
                dict(
                    trigger=trigger,
                    cursor=observation["cursor"],
                    revision=observation["revision"],
                    failures=sorted(new_failures),
                    round=max(observation["rounds"], default=0),
                )
            )
            if key == state.get("last_trigger"):
                return record("deduplicated")
            state.update(last_trigger=key, seen=list(observation["failures"]))
            if trigger == "plateau":
                state["last_window"] = points[-1]["round"]
            record("diagnosing", proposal_id=key, trigger=trigger, cursor=observation["cursor"])
            try:
                if self.diagnose is None:
                    from .diagnosis import diagnose

                    proposal = diagnose(self.directory / "diagnoses" / key, self.config, observation, trigger)
                else:
                    proposal = self.diagnose(observation, trigger)
                record("proposal", proposal_id=key, proposal=proposal)
                if not isinstance(proposal, dict) or set(proposal) != {"hypothesis", "expected_effect", "patch"}:
                    raise ValueError("Diagnosis requires hypothesis, expected_effect and patch")
                explanations = (proposal[k] for k in ("hypothesis", "expected_effect"))
                if not all(isinstance(value, str) and value.strip() for value in explanations):
                    raise ValueError("Diagnosis must explain its hypothesis and expected effect")
                if not proposal["patch"]:
                    return record("no_change")
                patch = canonical_patch(proposal["patch"], self.config["allow"])
                current = self.read(self.run, self.config["metric"], now)
                # Intermediate stages and another failed round do not resolve an
                # exception. A successful completion requires a fresh diagnosis.
                evidence_changed = current["cursor"] != observation["cursor"]
                if trigger == "exception":
                    evidence_changed = current["successful_rounds"] != observation["successful_rounds"]
                if trigger == "plateau" and PROMPT_PARAMETER in self.config["allow"]:
                    evidence_changed = current.get("prompt") != observation.get("prompt") or [
                        p["score"] for p in current["scores"][-1:]
                    ] != [p["score"] for p in observation["scores"][-1:]]
                if current["uncertain"] or current["terminal"]:
                    return record("conflict")
                if current["revision"] != observation["revision"] or evidence_changed:
                    return record("conflict")
                preview = hotfix.preview(self.run, patch, expected_revision=current["revision"])
                changes = preview["changes"]
                delta = check_patch(preview["before"], preview["after"], patch, self.config["allow"])
                if PROMPT_PARAMETER in delta:
                    if at(patch, PROMPT_PARAMETER)["sha256"] != current.get("prompt", {}).get("sha256"):
                        raise ValueError("Prompt digest differs from current retained snapshot")
                state["pending"] = dict(
                    reason="meta-agent:" + key,
                    base_revision=current["revision"],
                    created_at=now,
                    patch=patch,
                    delta=delta,
                    changes_digest=digest(changes),
                    baseline=observation["scores"][-1]["score"] if observation["scores"] else None,
                )
                record("intent", delta=delta)
                return self._submit(state["pending"], record)
            except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
                return record("diagnosis_failed", error=type(exc).__name__, reason=str(exc)[:2000])

    def _submit(self, pending, record):
        result = self.submit(
            self.run, pending["patch"], reason=pending["reason"], expected_revision=pending["base_revision"]
        )
        pending["revision"] = result["revision"]
        return record("queued", revision=result["revision"])
