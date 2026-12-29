# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate and enqueue component patches without taking ownership of a running run."""

import copy
import json
from datetime import UTC, datetime
from pathlib import Path

from filelock import FileLock

from corsi.kernel.hotfix import control_directory, requests
from corsi.kernel.recipe import _no_secrets, normalize_recipe, normalize_worker_binding
from corsi.substrate.configuration import fields, json_copy
from corsi.substrate.storage._archive_storage import durable_publish, encode_json, read_regular


def locate(directory):
    from corsi.kernel.assembly import recipe_identity_path

    directory = Path(directory).resolve()
    if (directory / "reports/experiment.json").is_file():
        directory = directory / "run"
    identity = json.loads(read_regular(directory, recipe_identity_path()))
    if not isinstance(identity.get("config"), dict):
        raise ValueError("Prepared Recipe identity is required")
    return directory, identity


def merge(base, patch):
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    result = copy.deepcopy(base) if isinstance(base, dict) else {}
    for key, value in patch.items():
        result[key] = merge(result.get(key), value)
    return result


def _binding(base, patch):
    if not isinstance(patch, dict):
        raise ValueError("Operator/Worker bindings must be mappings")
    # Selecting a new implementation discards the former implementation's parameters.
    if "use" in patch or "module" in patch or "name" in patch:
        return copy.deepcopy(patch)
    return merge(base, patch)


def _worker_binding(base, patch):
    result = _binding(base, patch)
    if "client" in patch:
        result["client"] = _binding((base or {}).get("client"), patch["client"])
    return result


def _effective(identity, revisions):
    config = copy.deepcopy(identity["config"])
    workers = {}
    overrides = set()
    for request in revisions:
        payload = request["changes"]
        for role, binding in payload.get("operators", {}).items():
            config["orchestrator"]["operators"][role] = {
                key: copy.deepcopy(value) for key, value in binding.items() if key != "retry_safe"
            }
        if "recipe_loop" in payload:
            config["loop"] = copy.deepcopy(payload["recipe_loop"])
        workers.update(copy.deepcopy(payload.get("workers", {})))
        overrides.update(payload.get("worker_overrides", ()))
        if "shared_worker" in payload:
            config["worker"] = copy.deepcopy(payload["shared_worker"])
    return config, workers, overrides


def _validate(config, workers, patch, directory, overrides=(), *, pythonpath_override=None):
    patch = json_copy(patch)
    _no_secrets(patch)
    sections = patch
    if not isinstance(sections, dict):
        raise ValueError("Hotfix patch must be a mapping")
    if not sections or set(sections) - {"orchestrator", "worker", "workers", "loop"}:
        raise ValueError("Hotfix accepts orchestrator.operators, worker(s) and loop resources only")
    original = copy.deepcopy(config)
    selected = sections.get("workers", {})
    if not isinstance(selected, dict) or set(selected) - set(config["orchestrator"]["operators"]):
        raise ValueError("workers must map existing operator roles to Worker bindings")
    from corsi.orchestration.assembly import operator_slots
    from corsi.substrate.process.pythonpath import (
        WorkspaceImportScope,
        effective_pythonpath_override,
        normalize_pythonpath,
    )

    effective_override = effective_pythonpath_override(pythonpath_override)
    if effective_override is not None:
        extra_pythonpath = list(effective_override)
    elif config.get("pythonpath"):
        extra_pythonpath = normalize_pythonpath(list(config["pythonpath"]), base_dir=directory)
    else:
        extra_pythonpath = []
    with WorkspaceImportScope(extra_pythonpath):
        _, fixed = operator_slots(config["orchestrator"])
        changed_roles = set()
        if "orchestrator" in sections:
            flow = fields(sections["orchestrator"], {}, ("operators",))
            changes = flow["operators"]
            if not isinstance(changes, dict) or set(changes) - set(config["orchestrator"]["operators"]):
                raise ValueError("Hotfix cannot add or remove operator roles")
            if set(changes) & set(fixed):
                raise ValueError("Operator implementation is fixed by this orchestrator")
            for role, value in changes.items():
                operators_cfg = config["orchestrator"]["operators"]
                operators_cfg[role] = _binding(operators_cfg.get(role), value)
                changed_roles.add(role)
        if "loop" in sections:
            loop = sections["loop"]
            allowed = {
                "max_attempts",
                "stage_timeout",
                "stage_overrides",
                "max_retries",
                "total_timeout",
                "budget",
                "scheduling",
            }
            if not isinstance(loop, dict) or set(loop) - allowed:
                raise ValueError("Hotfix loop accepts resource limits only")
            if "budget" in loop and (
                not isinstance(loop["budget"], dict) or set(loop["budget"]) - {"token_limit", "cost_limit"}
            ):
                raise ValueError("Hotfix cannot change pricing, currency or cost basis")
            config["loop"] = merge(config["loop"], loop)
        optimize_worker = workers.get("optimize", original["worker"])
        if "optimize" in selected or ("worker" in sections and "optimize" not in overrides):
            optimize_worker = _worker_binding(optimize_worker, selected.get("optimize", sections.get("worker")))
        config["worker"] = optimize_worker
        resolved = normalize_recipe(
            config,
            base_dir=directory,
            frozen=True,
            pythonpath_override=effective_override,
        )
        normalized = resolved.config
        operators = normalized["orchestrator"]["operators"]
        consumers = set()
        for role in operators:
            capabilities = resolved.implementations.get(f"orchestrator.operators.{role}", {}).get(
                "required_capabilities", ()
            )
            if role in ("diagnose", "optimize") or "model" in capabilities:
                consumers.add(role)
        if set(selected) - consumers:
            raise ValueError("Selected operator role has no Worker model capability")
        changes = dict(operators={})
        for role in changed_roles:
            binding = operators.get(role)
            if binding != original["orchestrator"]["operators"].get(role):
                info = resolved.implementations.get(f"orchestrator.operators.{role}", {})
                changes["operators"][role] = dict(binding, retry_safe=info.get("retry_safe"))

        if "worker" in sections:
            shared, _ = normalize_worker_binding(
                _worker_binding(original["worker"], sections["worker"]), recipe=normalized, base_dir=directory
            )
            selected = dict({role: shared for role in consumers if role not in overrides}, **selected)
            if shared != original["worker"]:
                changes["shared_worker"] = shared
        worker_changes = {}
        for role, patch_worker in selected.items():
            old = workers.get(role, original["worker"])
            worker, worker_info = normalize_worker_binding(
                _worker_binding(old, patch_worker), recipe=normalized, base_dir=directory
            )
            operator_info = resolved.implementations.get(f"orchestrator.operators.{role}", {})
            backend = operator_info.get("required_worker_backend")
            if backend is not None and worker_info.get("worker_backend") != backend:
                raise ValueError(f"{role} requires a {backend} Worker")
            needs_edit = "worker_edit" in operator_info.get("required_capabilities", ())
            if needs_edit and "edit" not in worker_info.get("worker_operations", ()):
                raise ValueError(f"{role} requires a Worker with edit capability")
            if (
                role == "optimize"
                and worker_info.get("worker_source") == "candidate_snapshot"
                and not operator_info.get("uses_worker_edit", False)
            ):
                raise ValueError("optimize candidate_snapshot Worker requires a native edit Optimize operator")
            if worker != old:
                worker_changes[role] = worker
        if worker_changes:
            changes["workers"] = worker_changes
        new_overrides = sorted(set(sections.get("workers", {})) - set(overrides))
        if new_overrides:
            changes["worker_overrides"] = new_overrides
        if "loop" in sections and normalized["loop"] != original["loop"]:
            loop = normalized["loop"]
            changes["recipe_loop"] = loop
            changes["loop"] = {key: value for key, value in loop.items() if key in sections["loop"]}
            changes["loop"].pop("budget", None)
            if "stage_overrides" in sections["loop"]:
                changes["loop"]["stage_overrides"] = loop.get("stage_overrides", {})
            if "scheduling" in sections["loop"]:
                changes["loop"]["scheduling"] = loop.get("scheduling", {})
            if "budget" in sections["loop"]:
                changes["budget"] = {key: loop["budget"].get(key) for key in ("token_limit", "cost_limit")}
        if not changes["operators"]:
            changes.pop("operators")
        if not changes:
            raise ValueError("Hotfix does not change the effective configuration")
        return changes


def configuration(directory, *, revisions=None):
    """Read effective Recipe configuration at an inspected revision snapshot.

    Pass revisions returned by inspect to preserve the reader's watermark.
    With no snapshot, inspect captures current requests under the control lock.
    This never publishes a request or changes the experiment Archive.
    """
    directory, identity = locate(directory)
    if revisions is None:
        revisions = inspect(directory)["revisions"]
    config, _, _ = _effective(identity, revisions)
    return config


def preview(directory, patch, *, expected_revision=None, pythonpath_override=None):
    """Validate a patch and return before/after configuration without publishing.

    The returned revision is captured under the same control lock as validation.
    Submit must still use expected_revision: a preview does not reserve a revision.
    Only the control directory/lock may be created; no request or Archive fact is written.
    """
    directory, identity = locate(directory)
    root = control_directory(directory)
    root.mkdir(exist_ok=True)
    with FileLock(root / "control.lock"):
        revisions = requests(directory)
        if expected_revision is not None and expected_revision != len(revisions):
            raise ValueError("Hotfix revision changed; inspect current revisions and retry")
        before, workers, overrides = _effective(identity, revisions)
        changes = _validate(
            copy.deepcopy(before),
            workers,
            patch,
            directory,
            overrides,
            pythonpath_override=pythonpath_override,
        )
        after, _, _ = _effective(identity, [*revisions, dict(changes=changes)])
        return dict(revision=len(revisions), before=before, after=after, changes=changes)


def submit(directory, patch, *, reason="", expected_revision=None, pythonpath_override=None):
    """Enqueue a validated patch. Invalid patches publish no request or Archive facts."""
    directory, identity = locate(directory)
    root = control_directory(directory)
    root.mkdir(exist_ok=True)
    with FileLock(root / "control.lock"):
        # Read committed terminal facts without opening a second Archive writer.
        from corsi.kernel.checkpoint.catalog import open_source

        archive, _, _ = open_source(directory)
        if archive.get("runtime:run:finished") is not None:
            raise ValueError("Completed runs cannot be hotfixed; branch into a new run")
        revisions = requests(directory)
        if expected_revision is not None and expected_revision != len(revisions):
            raise ValueError("Hotfix revision changed; inspect current revisions and retry")
        config, workers, overrides = _effective(identity, revisions)
        changes = _validate(
            config,
            workers,
            patch,
            directory,
            overrides,
            pythonpath_override=pythonpath_override,
        )
        value = dict(
            revision=len(revisions) + 1, created_at=datetime.now(UTC).isoformat(), reason=reason, changes=changes
        )
        durable_publish(root / f"request-{value['revision']:08d}.json", encode_json(value))
        return dict(status="queued", run_id=identity["run_id"], **value)


def inspect(directory):
    directory, identity = locate(directory)
    root = control_directory(directory)
    if not root.exists():
        return dict(run_id=identity["run_id"], revisions=[], rounds=[])
    with FileLock(root / "control.lock"):
        from corsi.kernel.checkpoint.catalog import open_source

        archive, _, _ = open_source(directory)
        rounds = []
        for record in archive.history():
            event = record["event"]
            key = event.get("metadata", {}).get("key", "")
            if key.startswith("hotfix:round:"):
                ref = event["artifacts"][0]
                saved = json.loads(read_regular(directory, ref["path"]))
                rounds.append(dict(key=key, revisions=[r["revision"] for r in saved["requests"]]))
        return dict(run_id=identity["run_id"], revisions=requests(directory), rounds=rounds)
