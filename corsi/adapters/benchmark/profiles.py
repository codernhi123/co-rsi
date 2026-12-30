# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Benchmark default variants, named data profiles, and provenance helpers."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

_ASSETS_ROOT = Path(__file__).resolve().parent


def _searchqa_smoke_splits() -> dict[str, str]:
    root = _ASSETS_ROOT / "searchqa" / "assets" / "smoke"
    return {
        "train": str(root / "train.jsonl"),
        "val": str(root / "val.jsonl"),
        "test": str(root / "test.jsonl"),
    }


IMPLICIT_VARIANTS = {"workbuddy_office": "composite"}
DEFAULT_VARIANTS: dict[str, str] = {
    **IMPLICIT_VARIANTS,
    "searchqa": "skillopt-hard-f1",
    "cannbench": "operator-split",
    "kitchen": "team",
}


def benchmark_profiles(name: str) -> dict[str, dict]:
    """Return supported named data profiles for a registered Benchmark."""
    if name == "searchqa":
        return {
            "smoke": {
                "source": "local",
                "seed": 0,
                "counts": {"train": 6, "val": 3, "test": 3},
                "splits": _searchqa_smoke_splits(),
            },
            "small": {
                "source": "skillopt2000",
                "seed": 42,
                "counts": {"train": 8, "val": 4, "test": 8},
            },
            "standard": {
                "source": "skillopt2000",
                "seed": 42,
                "counts": {"train": 32, "val": 16, "test": 32},
            },
        }
    if name == "aime":
        return {
            "smoke": {
                "seed": 42,
                "counts": {"train": 4, "val": 2, "test": 4},
            },
            "standard": {
                "seed": 42,
                "counts": {"train": 15, "val": 5, "test": 10},
            },
        }
    if name == "hello_world":
        return {
            "smoke": {},
            "standard": {},
        }
    if name in ("hotpotqa", "musique", "nq", "triviaqa"):
        return {
            "smoke": {
                "source": "local",
                "seed": 42,
            },
            "standard": {
                "source": "local",
                "seed": 42,
            },
        }
    return {}


def expand_benchmark_reference(
    reference: dict,
    *,
    apply_defaults: bool = False,
) -> tuple[dict, dict[str, str], str | None]:
    """Expand optional variant/profile defaults on a Benchmark reference.

    User-supplied values always take precedence over profile and component defaults.
    Returns ``(canonical_reference, provenance, profile_name)`` where ``profile`` has
    been stripped from ``canonical_reference`` so downstream binding validation stays
    strict.
    """
    if not isinstance(reference, dict):
        return reference, {}, None
    resolved = deepcopy(reference)
    provenance: dict[str, str] = {}
    name = resolved.get("use")
    profile = resolved.pop("profile", None)
    if profile is not None and (not isinstance(profile, str) or not profile.strip()):
        raise ValueError("evaluation.benchmark.profile: expected a nonempty string")

    if "use" in resolved:
        provenance["evaluation.benchmark.use"] = "user"

    if isinstance(name, str) and name in DEFAULT_VARIANTS and "variant" not in resolved:
        if profile is not None or apply_defaults or name in IMPLICIT_VARIANTS:
            resolved["variant"] = DEFAULT_VARIANTS[name]
            provenance["evaluation.benchmark.variant"] = "default:benchmark"
    elif "variant" in resolved:
        provenance["evaluation.benchmark.variant"] = "user"

    profiles = benchmark_profiles(name) if isinstance(name, str) else {}
    user_config = resolved.get("config")
    if user_config is not None and not isinstance(user_config, dict):
        raise ValueError("evaluation.benchmark.config must be a mapping")

    profile_config: dict | None = None
    profile_source: str | None = None
    if profile is not None:
        if not profiles or profile not in profiles:
            available = ", ".join(sorted(profiles)) or "none"
            raise ValueError(
                f"evaluation.benchmark.profile: unknown profile {profile!r} for benchmark {name!r} "
                f"(available: {available})"
            )
        profile_config = deepcopy(profiles[profile])
        profile_source = f"profile:{profile}"
        provenance["evaluation.benchmark.profile"] = "user"
    elif apply_defaults and user_config is None and "standard" in profiles:
        profile_config = deepcopy(profiles["standard"])
        profile_source = "default:benchmark"

    if profile_config is not None:
        merged_config = dict(profile_config)
        for key, value in (user_config or {}).items():
            if key == "counts" and isinstance(value, dict) and isinstance(merged_config.get("counts"), dict):
                merged_counts = dict(merged_config["counts"], **value)
                merged_config["counts"] = merged_counts
                provenance["evaluation.benchmark.config.counts"] = "user"
            else:
                merged_config[key] = deepcopy(value)
                provenance[f"evaluation.benchmark.config.{key}"] = "user"
        for key in profile_config:
            prov_key = f"evaluation.benchmark.config.{key}"
            provenance.setdefault(prov_key, profile_source or "default:benchmark")
        resolved["config"] = merged_config
    elif isinstance(user_config, dict):
        for key in user_config:
            provenance[f"evaluation.benchmark.config.{key}"] = "user"

    return resolved, provenance, profile
