"""Resolve Benchmark references for Recipe and Experiment assembly."""

import hashlib
from copy import deepcopy
from importlib import import_module
from pathlib import Path

from corsi.adapters.benchmark.registration import registration


def validate_reference(reference):
    if not isinstance(reference, dict):
        raise ValueError("Benchmark reference must be a mapping")
    common = {"config", "metering"}
    named = "use" in reference
    fields = {"use", "variant"} if named else {"module", "name"}
    if set(reference) - (fields | common):
        raise ValueError("Benchmark reference requires either use/variant or module/name")
    required = ("use",) if named else ("module", "name")
    if any(not isinstance(reference.get(key), str) or not reference[key].strip() for key in required):
        raise ValueError("Benchmark reference requires either use/variant or module/name")
    if not named and any(not all(part.isidentifier() for part in reference[key].split(".")) for key in required):
        raise ValueError("Benchmark module and name must be dotted Python identifiers")
    if "variant" in reference and (not isinstance(reference["variant"], str) or not reference["variant"].strip()):
        raise ValueError("Benchmark variant must be a nonempty string")
    if not isinstance(reference.get("config", {}), dict):
        raise ValueError("Benchmark config must be a mapping")
    if "metering" in reference and reference["metering"] not in ("none", "external", "gateway"):
        raise ValueError("Benchmark metering must be none, external or gateway")


def resolve_reference(reference) -> dict:
    """Return the literal module, class name, and options selected by a reference."""
    validate_reference(reference)
    config = deepcopy(reference.get("config", {}))
    if "use" in reference:
        entry = registration(reference["use"], reference.get("variant"))
        binding = entry.binding(config)
    else:
        binding = dict(module=reference["module"], name=reference["name"], config=config)
    if "metering" in reference:
        binding["metering"] = reference["metering"]
    return binding


def resolve_type(reference) -> type:
    """Import only the selected Benchmark definition."""
    binding = resolve_reference(reference)
    target = import_module(binding["module"])
    for part in binding["name"].split("."):
        target = getattr(target, part, None)
    if not isinstance(target, type):
        raise ValueError(f"Benchmark {binding['module']}:{binding['name']} must be a class")
    return target


def create_instance(benchmark, prepared, context):
    """Bind a runtime instance of the selected Benchmark."""
    instance = benchmark.create(prepared, context)
    if not isinstance(instance, benchmark) or not callable(getattr(instance, "grade", None)):
        raise ValueError("Benchmark.create must return an instance of the selected Benchmark with grade")
    return instance


def resolve_input_paths(reference, base_dir):
    config = reference.get("config")
    if not isinstance(config, dict) or "use" not in reference:
        return
    entry = registration(reference["use"], reference.get("variant"))
    resolve_paths = getattr(entry.dataset_provider(), "resolve_input_paths", None)
    if resolve_paths is not None:
        resolve_paths(config, base_dir)


def experiment_name(reference):
    return reference.get("use") or reference.get("name")


def experiment_entry(reference):
    validate_reference(reference)
    if "use" in reference:
        return registration(reference["use"], reference.get("variant"))
    return None


def experiment_binding(reference):
    entry = experiment_entry(reference)
    config = reference.get("config", {})
    provider = entry.dataset_provider() if entry is not None else None
    recipe_config = getattr(provider, "experiment_config", None)
    return dict(reference, config=recipe_config(config)) if recipe_config is not None else reference


def dataset_provider(reference):
    entry = experiment_entry(reference)
    provider = entry.dataset_provider() if entry is not None else None
    return provider if provider is not None else resolve_type(experiment_binding(reference))


def verify_dataset_inputs(plan):
    """Verify any source file digests declared by an Experiment dataset planner."""
    for item in (plan or {}).get("input_resources", ()):
        path = Path(item["path"])
        if not path.is_absolute() or path.is_symlink() or not path.is_file():
            raise ValueError(f"Invalid Benchmark source file: {path}")
        with path.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != item["sha256"]:
            raise ValueError(f"Benchmark source file changed after planning: {path}")
