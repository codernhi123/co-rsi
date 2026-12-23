# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only archived resource export and provenance checks."""

import hashlib
import json
from pathlib import Path

import yaml

from corsi.contracts.methods import SOURCE_BACKENDS, completed, current_source_path
from corsi.contracts.models import FileState
from corsi.report.reading_view import read_report, reading_directory, scoped_reading
from corsi.substrate.storage._archive_storage import read_regular
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.component_rules import component_for, component_names, snapshot_rules
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


def resolve_source_run(directory):
    """Resolve either a managed experiment root or a direct kernel run directory."""
    path = Path(directory).resolve()
    if (path / "archive.jsonl").is_file():
        return path
    managed = path / "run"
    if (managed / "archive.jsonl").is_file():
        return managed
    raise ValueError(f"Source run archive not found: {directory}")


@scoped_reading
def selected_resources(directory, requested=None):
    run_dir = resolve_source_run(directory)
    report = read_report(run_dir)
    if not report["complete_read"] or not report["selected_version"]:
        raise ValueError("Frozen transfer requires a completed, readable source run")
    read_root = reading_directory(run_dir, sequence=report.get("sequence"))
    store = SnapshotStore(read_root, FileRules(lambda _: True, "resource transfer"), create=False)
    selected, root = store.load(report["selected_version"]), store.load(report["root_id"])
    declarations = snapshot_rules(root.files)

    def classify(path):
        return component_for(path, declarations)

    changed = {
        path for path in set(root.files) | set(selected.files) if root.files.get(path) != selected.files.get(path)
    }
    if any(classify(path) is None for path in changed):
        raise ValueError("Source changed fixed harness files")
    if requested is None:
        requested = sorted({classify(path) for path in changed})
        if not requested:
            raise ValueError("Source run has no evolved resources to transfer")
    else:
        requested = list(component_names(list(requested), "transfer.resources", declarations=declarations))
    files = {path: state for path, state in selected.files.items() if classify(path) in requested}
    archive = Archive(read_root, report["run_id"], snapshots={report["run_id"]: store}, read_only=True)
    identity = None
    for row in archive.query(kind="runtime_recorded"):
        event = row["event"]
        if event.get("metadata", {}).get("key") == "recipe:identity":
            identity = json.loads(read_regular(run_dir, event["artifacts"][0]["path"]))
    if identity is None:
        raise ValueError("Missing source runtime identity")
    if not completed(report, recipe=identity["config"]) or report["reason"] == "evaluation_only":
        raise ValueError("Frozen transfer requires a completed, readable source run")
    provenance = dict(
        source_run_id=report["run_id"],
        selected_version=selected.snapshot_id,
        root_id=root.snapshot_id,
        source_run=str(run_dir),
        resources=requested,
        files={
            path: dict(sha256=hashlib.sha256(state.content).hexdigest(), executable=state.executable)
            for path, state in sorted(files.items())
        },
        removed=sorted(path for path in root.files if classify(path) in requested and path not in files),
        target_adapter=identity["config"]["target"]["adapter"],
    )
    return provenance, files, dict(root.files)


def rebase_source_export(files, source_root, removed, backend):
    """Translate a frozen source export without changing archived provenance."""
    if backend not in SOURCE_BACKENDS or "components.yaml" not in source_root:
        return files, source_root, removed
    rules = snapshot_rules(source_root)
    old_code = rules.get("code", [])
    new_code = [current_source_path(path, backend) for path in old_code]
    if old_code == new_code:
        return files, source_root, removed

    def rebase(tree):
        mapped = {current_source_path(path, backend): state for path, state in tree.items()}
        if len(mapped) != len(tree):
            raise ValueError("Archived source paths collide with destination source paths")
        return mapped

    rebased_root = rebase(source_root)
    rebased_root["components.yaml"] = FileState(
        yaml.safe_dump(dict(rules, code=new_code), sort_keys=True).encode(),
        source_root["components.yaml"].executable,
    )
    rebased_files = rebase(files)
    if "components.yaml" in rebased_files:
        if rebased_files["components.yaml"] != source_root["components.yaml"]:
            raise ValueError("Archived candidate changed its fixed component declaration")
        rebased_files["components.yaml"] = rebased_root["components.yaml"]
    return rebased_files, rebased_root, [current_source_path(path, backend) for path in removed]


__all__ = ["rebase_source_export", "resolve_source_run", "selected_resources"]
