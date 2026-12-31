# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Export a selected CO-RSI snapshot as a ZIP using the runtime's snapshot reader."""

import os
import sys
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


def export_snapshot(run_dir: Path, snapshot_id: str, target: Path) -> None:
    try:
        from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
    except ImportError as exc:
        raise RuntimeError("导出快照需要安装 corsi 运行时。") from exc
    store = SnapshotStore(run_dir, FileRules(lambda _: True, "export"), create=False)
    snapshot = store.load(snapshot_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".zip", delete=False) as staging:
        temporary = Path(staging.name)
    try:
        with ZipFile(temporary, "w") as archive:
            for path, state in sorted(snapshot.files.items()):
                entry = ZipInfo(path)
                entry.create_system = 3
                entry.external_attr = (0o100755 if state.executable else 0o100644) << 16
                archive.writestr(entry, state.content, compress_type=ZIP_DEFLATED)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    export_snapshot(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]))
