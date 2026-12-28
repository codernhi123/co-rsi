# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Office task preparation and the SandboxAgent bundle handoff."""

import hashlib
import io
import tarfile

from corsi.adapters.benchmark.judge.checks import digest
from corsi.contracts.benchmark import Task
from corsi.contracts.evaluation_artifacts import ArtifactManifest
from corsi.substrate.sandbox.payload import (
    extract_tar_to_bytes_map,
    pack_relative_tar,
    relative_path,
    sanitize_copy_out_tar,
)

from . import rule

EXECUTION = dict(workspace=dict(kind="sandbox_image"), result=dict(kind="sandbox_artifacts"))


def partition(data, keys):
    """Read the compressed dataset once. Only selected task files enter the prepared run."""
    packages = {key: {} for key in keys}
    shared = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r|gz") as source:
        for member in source:
            if not member.isfile():
                continue
            path = member.name
            if path.startswith(f"{rule.DATASET}/shared/verifier/") and path.endswith(".py"):
                shared[path] = source.extractfile(member).read()
            elif path.startswith(f"{rule.DATASET}/tasks/"):
                task = path.split("/")[2]
                if task in packages:
                    packages[task][path] = source.extractfile(member).read()
    for key, files in packages.items():
        yield key, files, pack_relative_tar({**shared, **files})


def prepare_tasks(config, context):
    tasks, public, private = [], [], {}
    data = rule.dataset_bytes(config["archive"])
    for key, files, package in partition(data, config["tasks"]):
        prefix = f"{rule.DATASET}/tasks/{key}/"
        prompt = files[prefix + "instruction.md"].decode()
        payload = dict(prompt=prompt, deliverable=rule.SAMPLE[key])
        resources = dict(cpu_cores=1, memory_mb=1024, isolation_level="runc")
        workspace = dict(image=config["image"], working_dir="/workspace", resources=resources)
        if config["include_inputs"]:
            bundle = files[prefix + "environment/workspace.tar.gz"]
            workspace["public_bundle"] = context.write_bytes(f"public/{key}.tar.gz", bundle)
            public.append(workspace["public_bundle"])
        binding = dict(workspace=workspace)
        identity = digest([rule.ARCHIVE_SHA, key, payload, binding])
        task = Task(key, identity, config["splits"][key], payload, execution_input=binding)
        tasks.append(task.to_record())
        private[key] = context.write_bytes(f"private/{key}.tar", package)
    return tasks, public, private


def submission(context, task, result):
    names = result.get("result_artifacts", {})
    if not isinstance(names, dict):
        raise ValueError("Invalid Office execution artifacts")
    if "deliverable" in names:
        if "sandbox_manifest" in names or "sandbox_bundle" in names:
            raise ValueError("Ambiguous Office handoff")
        return context.read_execution_artifact(result, "deliverable")
    if not names:
        return None
    raw = context.read_execution_artifact(result, "sandbox_manifest")
    manifest = ArtifactManifest.from_json(raw.decode())
    identity = manifest.task_id, manifest.snapshot_id
    if not manifest.snapshot_id or identity != (task.task_id, result.get("snapshot_id")):
        raise ValueError("Mismatched Office sandbox identity")
    if manifest.handoff_mode != "bundle" or manifest.rejected_unsafe:
        raise ValueError("Expected an intact Office sandbox bundle")
    bundle = context.read_execution_artifact(result, "sandbox_bundle")
    clean, _ = sanitize_copy_out_tar(bundle)
    files = extract_tar_to_bytes_map(clean)
    expected = rule.SAMPLE[task.task_id]
    entries = [item for item in manifest.collected if relative_path(item.path) == expected]
    if not entries and expected not in files:
        return None
    entry, = entries
    value = files[expected]
    if len(value) != entry.size_bytes or hashlib.sha256(value).hexdigest() != entry.sha256:
        raise ValueError("Invalid Office bundle digest")
    return value
