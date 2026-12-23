# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Plan and materialize a pinned, private SWE-bench instance manifest."""

import re
from collections import Counter
from pathlib import Path

from corsi.adapters.benchmarks.pinned_data import digest
from corsi.substrate.configuration import text
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular

from . import lite, verified
from .local_images import image_options

LOCAL_MANIFEST = "local_manifest"
LITE_SOURCE = "swebench_lite_v1"
VERIFIED_SOURCE = "swebench_verified_v1"
SPLITS = ("train", "val", "test")
GENERATED_MANIFEST = "dataset/manifest.json"


def _manifest(config, *, cancelled):
    if cancelled():
        raise InterruptedError("SWE-bench manifest preparation cancelled")
    path = Path(config["manifest"])
    content = read_regular(path.parent, path.name)
    if digest(content) != config["sha256"]:
        raise ValueError("SWE-bench manifest digest differs from its pinned identity")
    entries = load_json_strict(content)
    if not isinstance(entries, list) or any(
        not isinstance(item, dict) or item.get("split") not in SPLITS for item in entries
    ):
        raise ValueError("Invalid SWE-bench manifest entries")
    actual = Counter(item["split"] for item in entries)
    if any(actual[split] != config["counts"][split] for split in SPLITS):
        raise ValueError("SWE-bench manifest split counts differ from the experiment")
    return content


class SWEBenchData:
    """Expose manifest preparation to Experiment without changing its Recipe binding."""

    source = LITE_SOURCE

    @staticmethod
    def resolve_input_paths(config, base_dir):
        if "manifest" in config:
            path = text(config["manifest"], "manifest")
            config["manifest"] = str((Path(base_dir) / path).resolve())

    @staticmethod
    def recipe_config(config):
        if set(config) - {"local_images"} != {"manifest"}:
            raise ValueError("A SWE-bench Recipe requires a manifest; use Experiment to select data")
        return dict(manifest=config["manifest"], **image_options(config))

    @staticmethod
    def validate_sampling(config):
        image_options(config)
        if set(config) - {"local_images"} == {"manifest"}:
            return False
        source = config.get("source", LITE_SOURCE)
        if source not in (LOCAL_MANIFEST, LITE_SOURCE, VERIFIED_SOURCE):
            raise ValueError("Unknown SWE-bench source")
        if config.get("scoring", "official") != "official":
            raise ValueError("SWE-bench requires the official scoring protocol")
        fields = {"manifest", "sha256"} if source == LOCAL_MANIFEST else {"instances"}
        if set(config) - {"source", "counts", "seed", "scoring", "local_images", *fields}:
            raise ValueError("Unknown SWE-bench config keys")
        counts = config.get("counts")
        count_error = "SWE-bench requires three nonnegative split counts and at least one task"
        if not isinstance(counts, dict) or set(counts) != set(SPLITS):
            raise ValueError(count_error)
        if any(type(count) is not int or count < 0 for count in counts.values()) or not sum(counts.values()):
            raise ValueError(count_error)
        if type(config.get("seed")) is not int:
            raise ValueError("SWE-bench seed must be an integer")
        if source == LITE_SOURCE:
            lite.validate_selection(config.get("instances"), counts)
        elif source == VERIFIED_SOURCE:
            verified.validate_selection(config.get("instances"), counts)
        else:
            manifest, sha256 = config.get("manifest"), config.get("sha256")
            absolute_manifest = isinstance(manifest, str) and Path(manifest).is_absolute()
            if not absolute_manifest or not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
                raise ValueError("SWE-bench requires a manifest path and its SHA-256")
        return True

    @staticmethod
    def experiment_config(config):
        path = config["manifest"] if set(config) - {"local_images"} == {"manifest"} else GENERATED_MANIFEST
        return dict(manifest=path, **image_options(config))

    @staticmethod
    def plan_dataset(config, context):
        if set(config) - {"local_images"} == {"manifest"}:
            return None
        result = dict(
            options=config,
            generated_resources=[
                dict(field="manifest", path=GENERATED_MANIFEST, kind="file"),
            ],
        )
        source = config.get("source", LITE_SOURCE)
        if source == LITE_SOURCE:
            return dict(result, data=lite.definition())
        if source == VERIFIED_SOURCE:
            return dict(result, data=verified.definition())
        _manifest(config, cancelled=context["cancelled"])
        source = dict(path=config["manifest"], sha256=config["sha256"])
        return dict(
            result,
            data=dict(kind=LOCAL_MANIFEST, files={}, manifest=source["path"], sha256=source["sha256"]),
            input_resources=[source],
        )

    @staticmethod
    def materialize_dataset(plan, context):
        options = plan["options"]
        destination = Path(context["root"]) / "dataset"
        source = options.get("source", LITE_SOURCE)
        if source == LITE_SOURCE:
            lite.prepare(
                destination,
                context["cache"],
                options["instances"],
                offline=context["offline"],
                cancelled=context["cancelled"],
            )
        elif source == VERIFIED_SOURCE:
            verified.prepare(
                destination,
                context["cache"],
                options.get("instances"),
                options["counts"],
                options["seed"],
                offline=context["offline"],
                cancelled=context["cancelled"],
                **image_options(options),
            )
        else:
            from .official import prepare_dependencies

            content = _manifest(options, cancelled=context["cancelled"])
            prepare_dependencies(
                (row["instance"] for row in load_json_strict(content)),
                offline=context["offline"],
                cancelled=context["cancelled"],
            )
            destination.mkdir()
            (destination / "manifest.json").write_bytes(content)


SWEBENCH = SWEBenchData()
