# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compatibility entry; maintained implementation lives in apps/rsi_lab."""
from pathlib import Path

_shared = Path(__file__).resolve().parents[3] / "apps/rsi_lab/tools" / Path(__file__).name
if not _shared.is_file():
    raise RuntimeError("Shared RSI Lab sources missing; install using deploy.py")
# Update loader metadata while executing in this module namespace.
# Shared helpers must keep the same globals so legacy monkeypatches still work.
globals()["__file__"] = str(_shared)
exec(compile(_shared.read_bytes(), __file__, "exec"), globals())
