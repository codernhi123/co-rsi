# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Canonical container image registry for the optional LiteAgent runtime image."""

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


IMAGE_SPECS: tuple[ImageSpec, ...] = (
    ImageSpec(
        target="liteagent",
        aliases=("corsi-liteagent:latest",),
        maturity="Optional",
        description="Minimal CO-RSI core runtime for containerized corsi liteagent-acp.",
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
        }
        for spec in IMAGE_SPECS
    ]
