# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unified local Docker bootstrap, digest resolution, locking, and cache management."""

from corsi.substrate.container.builder import (
    ContainerBuildError,
    build_lock,
    classify_build_failure,
    ensure_image,
    list_local_images,
    prune_unused_images,
)
from corsi.substrate.container.registry import (
    DOCKERFILE,
    IMAGE_SPECS,
    TARGETS,
    ImageSpec,
    get_image_spec,
    list_images,
    resolve_target,
)
from corsi.substrate.container.resolver import (
    collect_build_args,
    collect_source_inputs,
    collect_wheel_inputs,
    compute_context_digest,
    image_ref,
    input_digest,
    materialize_build_context,
    resolve_input_entries,
    resolve_platform,
    source_digest,
)

__all__ = [
    "DOCKERFILE",
    "IMAGE_SPECS",
    "TARGETS",
    "ContainerBuildError",
    "ImageSpec",
    "build_lock",
    "classify_build_failure",
    "collect_build_args",
    "collect_source_inputs",
    "collect_wheel_inputs",
    "compute_context_digest",
    "ensure_image",
    "get_image_spec",
    "image_ref",
    "input_digest",
    "list_images",
    "list_local_images",
    "materialize_build_context",
    "prune_unused_images",
    "resolve_input_entries",
    "resolve_platform",
    "resolve_target",
    "source_digest",
]
