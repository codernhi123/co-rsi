# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Selected snapshot resource export, installation, and application transfer checks."""

from pathlib import Path

from corsi.harness.components import component_for, snapshot_rules
from corsi.harness.harness_options import normalize_native
from corsi.report import comparison as _comparison
from corsi.report.transfer import (
    rebase_source_export as rebase_source_export,
)
from corsi.report.transfer import (
    resolve_source_run as resolve_source_run,
)
from corsi.report.transfer import (
    selected_resources as selected_resources,
)


def install_resources(destination, files, source_root, requested):
    destination = Path(destination)
    declarations = snapshot_rules(source_root) if "components.yaml" in source_root else None

    def classify(path):
        return component_for(path, declarations)

    target = {path.relative_to(destination).as_posix(): path for path in destination.rglob("*") if path.is_file()}
    fixed = {path for path in set(source_root) | set(target) if classify(path) not in requested}
    for path in fixed:
        state, current = source_root.get(path), target.get(path)
        if state is None or current is None or current.read_bytes() != state.content:
            raise ValueError("Frozen transfer requires identical fixed harness resources: " + path)
        if bool(current.stat().st_mode & 0o111) != state.executable:
            raise ValueError("Fixed harness executable flag differs: " + path)
    # Remove only individual registered resource files; no recursive filesystem deletion.
    for path, current in target.items():
        if classify(path) in requested:
            current.unlink()
    for path, state in files.items():
        current = destination / path
        current.parent.mkdir(parents=True, exist_ok=True)
        current.write_bytes(state.content)
        current.chmod(0o755 if state.executable else 0o644)


def transfer_inputs(candidate, config, *, source_run=None, transfer=None):
    """Verify frozen transfer inputs using full native harness normalization."""
    return _comparison.transfer_inputs(
        candidate,
        config,
        source_run=source_run,
        transfer=transfer,
        normalize_config=normalize_native,
        source_resolver=resolve_source_run,
        resource_reader=selected_resources,
        source_rebaser=rebase_source_export,
    )
