# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Direct CLI runtime provider for local ACP harnesses."""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from corsi.harness.runtime.protocol import RuntimeHandle
from corsi.harness.transport.specs import build_acp_spawn_spec


class DirectCliRuntimeProvider:
    """RuntimeProvider wrapping build_acp_spawn_spec for direct CLI ACP harnesses."""

    def __init__(
        self,
        backend: str,
        *,
        home_dir: Path | None = None,
        candidate_binary: Path | None = None,
        adapter_command: Sequence[str] = (),
        model_env: Mapping[str, str] | None = None,
    ) -> None:
        self.backend = backend
        self._home_dir = Path(home_dir) if home_dir is not None else None
        self._candidate_binary = Path(candidate_binary) if candidate_binary is not None else None
        self._adapter_command = tuple(adapter_command)
        self._model_env = dict(model_env) if model_env else {}

    async def start(
        self,
        *,
        working_dir: Path | None = None,
        home_dir: Path | None = None,
        model_env: Mapping[str, str] | None = None,
        candidate_dir: Path | None = None,
        candidate_binary: Path | None = None,
        adapter_command: Sequence[str] = (),
    ) -> RuntimeHandle:
        """Prepare isolated HOME config and SpawnSpec for a direct CLI ACP harness."""
        supplied_home = home_dir if home_dir is not None else self._home_dir
        owns_home_dir = supplied_home is None
        if supplied_home is None:
            resolved_home = Path(tempfile.mkdtemp(prefix=f"corsi-{self.backend}-home-")).resolve()
        else:
            resolved_home = Path(supplied_home).resolve()

        try:
            merged_env = dict(self._model_env)
            if model_env:
                merged_env.update({str(k): str(v) for k, v in model_env.items()})
            if candidate_dir is not None:
                merged_env.setdefault("CORSI_CANDIDATE_DIR", str(Path(candidate_dir).resolve()))

            effective_bin = candidate_binary if candidate_binary is not None else self._candidate_binary
            effective_cmd = tuple(adapter_command) if adapter_command else self._adapter_command

            spawn_spec = build_acp_spawn_spec(
                self.backend,
                home_dir=resolved_home,
                model_env=merged_env or None,
                candidate_binary=effective_bin,
                adapter_command=effective_cmd,
            )
            resolved_working = Path(working_dir).resolve() if working_dir is not None else resolved_home
            resolved_working.mkdir(parents=True, exist_ok=True)
        except BaseException:
            if owns_home_dir:
                shutil.rmtree(resolved_home, ignore_errors=True)
            raise

        return RuntimeHandle(
            backend=self.backend,
            spawn_spec=spawn_spec,
            working_dir=resolved_working,
            home_dir=resolved_home,
            metadata={"owns_home_dir": owns_home_dir, "provider": "direct_cli"},
        )

    @staticmethod
    async def stop(handle: RuntimeHandle) -> None:
        """Remove provider-owned temporary HOME directory idempotently."""
        if handle.metadata.get("owns_home_dir") and handle.home_dir is not None:
            shutil.rmtree(handle.home_dir, ignore_errors=True)
