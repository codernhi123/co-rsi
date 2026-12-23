# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Opt-in preinstalled SWE-bench instance images for the local Docker Engine."""

import json
import re
from pathlib import Path
from types import SimpleNamespace


def image_options(config):
    if "local_images" not in config:
        return {}
    images = config["local_images"]
    if not isinstance(images, dict) or set(images) != {"arch", "namespace", "tag"}:
        raise ValueError("SWE-bench local_images requires arch, namespace and tag")
    namespace, tag = images["namespace"], images["tag"]
    valid_namespace = isinstance(namespace, str) and re.fullmatch(r"[a-z0-9]+(?:[._/-][a-z0-9]+)*", namespace)
    valid_tag = isinstance(tag, str) and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", tag)
    if images["arch"] != "arm64" or not valid_namespace or not valid_tag:
        raise ValueError("Invalid SWE-bench local_images architecture, namespace or tag")
    return {"local_images": dict(images)}


def available_instances(ids, images):
    import docker

    client = docker.from_env()
    try:
        tags = {}
        for image in client.images.list():
            if image.attrs.get("Architecture") != images["arch"] or image.attrs.get("Os") != "linux":
                continue
            for tag in image.tags:
                tags[tag] = image.id
    finally:
        client.close()
    prefix = f"{images['namespace']}/sweb.eval.{images['arch']}."
    available = {}
    for value in ids:
        key = f"{prefix}{value.lower().replace('__', '_1776_')}:{images['tag']}"
        if key in tags:
            available[value] = tags[key]
    return available


def _isolated_client(client, key, image):
    # The harness falls back to pulling a missing tag. Bind the inspected image ID instead.
    def get(name):
        if name != key:
            raise ValueError("Unexpected SWE-bench image")
        return image

    def create(**kwargs):
        kwargs["image"] = get(kwargs["image"]).id
        return client.containers.create(
            network_mode="none",
            security_opt=["no-new-privileges"],
            mem_limit="5g",
            nano_cpus=4_000_000_000,
            pids_limit=256,
            **kwargs,
        )

    return SimpleNamespace(api=client.api, images=SimpleNamespace(get=get), containers=SimpleNamespace(create=create))


def run_local(run_id, timeout, images, image_id):
    import docker
    from swebench.harness.reporting import make_run_report
    from swebench.harness.run_evaluation import run_instance
    from swebench.harness.test_spec.test_spec import make_test_spec

    (row,) = json.loads(Path("dataset.json").read_bytes())
    (pred,) = json.loads(Path("predictions.json").read_bytes())
    spec = make_test_spec(row, arch=images["arch"], namespace=images["namespace"], instance_image_tag=images["tag"])
    client = docker.from_env()
    try:
        image = client.images.get(spec.instance_image_key)
        if image.id != image_id:
            raise ValueError("SWE-bench local image changed after preparation")
        if image.attrs["Architecture"] != images["arch"] or image.attrs["Os"] != "linux":
            raise ValueError("Unexpected SWE-bench image platform")
        setup = {"source /opt/miniconda3/bin/activate", "conda activate testbed", "python -m pip install -e ."}
        spec.eval_script_list[:] = ["export PYTHONPATH=/testbed"] + [
            # On shallow roots git show dumps the whole tree, including non-UTF-8 files.
            ("git show --no-patch" if line == "git show" else line)
            for line in spec.eval_script_list
            if line not in setup
        ]
        if pred["model_patch"]:
            bound = _isolated_client(client, spec.instance_image_key, image)
            run_instance(spec, pred, False, False, bound, run_id, timeout=timeout)
        make_run_report({row["instance_id"]: pred}, [row], run_id)
        Path("image.json").write_text(json.dumps(dict(key=spec.instance_image_key, id=image.id)), encoding="utf-8")
    finally:
        client.close()
