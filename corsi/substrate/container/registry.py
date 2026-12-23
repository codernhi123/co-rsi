# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Canonical container image registry for local self-bootstrap builds."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

DOCKERFILE = Path("corsi/substrate/container/runtime/Dockerfile")


@dataclass(frozen=True)
class ImageSpec:
    """Declarative metadata for a managed local CO-RSI container image target."""

    target: str
    aliases: tuple[str, ...]
    maturity: str
    description: str
    forced_platform: str | None = None
    requires_source_cache: bool = False


IMAGE_SPECS: tuple[ImageSpec, ...] = (
    ImageSpec(
        target="framework",
        aliases=("corsi-corsi:latest",),
        maturity="GA",
        description="Core CO-RSI runtime, Broker, and LiteAgent container environment.",
    ),
    ImageSpec(
        target="jiuwenswarm",
        aliases=("corsi-jiuwenswarm:latest",),
        maturity="GA",
        description="Core runtime plus JiuwenSwarm backend environment.",
        forced_platform="linux/amd64",
        requires_source_cache=True,
    ),
    ImageSpec(
        target="codex",
        aliases=("corsi-codex:0.172.0", "corsi-codex:latest"),
        maturity="Experimental",
        description="Core runtime plus pinned OpenAI Codex CLI backend.",
    ),
    ImageSpec(
        target="dsh",
        aliases=("corsi-dsh:0.2.2rc2",),
        maturity="Experimental",
        description="Core runtime plus prebuilt DSH runtime wheel.",
    ),
    ImageSpec(
        target="pi",
        aliases=("corsi-pi:1.6.0",),
        maturity="Experimental",
        description="Core runtime plus Node.js and Pi coding agent CLI.",
    ),
    ImageSpec(
        target="claude",
        aliases=("corsi-claude:2.1.332",),
        maturity="Experimental",
        description="Core runtime plus pinned Claude Code CLI SDK.",
    ),
)

TARGETS: dict[str, str] = {alias: spec.target for spec in IMAGE_SPECS for alias in spec.aliases}


def get_image_spec(name_or_ref: str) -> ImageSpec:
    """Resolve either a Dockerfile target name or canonical image tag to its ImageSpec."""
    for spec in IMAGE_SPECS:
        if name_or_ref == spec.target or name_or_ref in spec.aliases:
            return spec
    available = ", ".join(spec.target for spec in IMAGE_SPECS)
    raise ValueError(f"Unknown managed container target {name_or_ref!r} (available: {available})")


def resolve_target(name_or_ref: str) -> str:
    """Return the Dockerfile stage target name for a target alias or image tag."""
    return get_image_spec(name_or_ref).target


def list_images() -> list[dict]:
    """Return serializable catalog entries for all managed container targets."""
    return [
        {
            "target": spec.target,
            "aliases": list(spec.aliases),
            "maturity": spec.maturity,
            "description": spec.description,
            "forced_platform": spec.forced_platform,
            "requires_source_cache": spec.requires_source_cache,
        }
        for spec in IMAGE_SPECS
    ]
