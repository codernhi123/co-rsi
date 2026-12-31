# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Install the CO-RSI workbench into the Gateway application plugin directory."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import shutil
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

PACKAGE_ID = "rsi-lab"
SOURCE = Path(__file__).resolve().parent
SHARED_APP = SOURCE.parents[1] / "corsi/lab"
SHARED_RECORDS = SOURCE.parents[1] / "corsi/report/records.py"
BUNDLED_RECORDS = "tools/_corsi_view_records.py"
BUNDLED_ASSISTANT = "tools/_corsi_assistant_store.py"
BUNDLED_SERVICE = "tools/_corsi_assistant_service.py"
IGNORED = shutil.ignore_patterns(
    "__pycache__",
    "*.pyc",
    "*.pyo",
    ".DS_Store",
    "logs",
    "local_runs",
    ".env",
    ".env.*",
    "model.env",
    "*.log",
)
REQUIRED_FILES = (
    BUNDLED_RECORDS,
    BUNDLED_ASSISTANT,
    BUNDLED_SERVICE,
    "extension.yaml",
    "extension.py",
    "manifest.json",
    "config.yaml",
    "tools/rsi_lab_api.py",
    "tools/rsi_lab_ownership.py",
    "tools/rsi_lab_dataset.py",
    "tools/rsi_lab_experiment_assistant.py",
    "tools/rsi_lab_native.cjs",
    "tools/rsi_lab_native.py",
    "tools/rsi_lab_cli.cjs",
    "tools/rsi_lab_snapshot_export.py",
    "tools/rsi_lab_core.py",
    "tools/rsi_lab_models.py",
    "tools/rsi_lab_game.py",
    "tools/rsi_lab_records.py",
    "tools/rsi_lab_cannbench.py",
    "tools/rsi_lab_cannbench_runtime.py",
    "tools/rsi_lab_local_model.py",
    "frontend/dist/index.html",
    "frontend/dist/fonts.css",
    "frontend/dist/tokens.css",
    "frontend/dist/theme.js",
    "frontend/dist/app.js",
    "frontend/dist/assistant-store.js",
    "frontend/dist/assistant-markdown.css",
    "frontend/dist/agent.js",
    "frontend/dist/agent-view.js",
    "frontend/dist/agent-view.css",
    "frontend/dist/model-settings.js",
    "frontend/dist/model-settings.css",
    "frontend/dist/styles.css",
    "frontend/dist/host-bridge.js",
    "frontend/dist/games/player.js",
    "frontend/dist/games/component.css",
    "frontend/dist/games/tank.html",
    "frontend/dist/games/tank.js",
    "frontend/dist/games/tank.css",
    "frontend/dist/games/kitchen.html",
    "frontend/dist/games/kitchen.js",
    "frontend/dist/games/kitchen.css",
    "frontend/dist/games/tetris.html",
    "frontend/dist/games/tetris.js",
    "frontend/dist/games/tetris.css",
    "frontend/dist/games/werewolf.html",
    "frontend/dist/games/werewolf.js",
    "frontend/dist/games/werewolf.css",
    "frontend/dist/experiment-assistant.js",
    "frontend/dist/experiment-assistant.css",
    "frontend/dist/bee-static.png",
)


def package_files(root: Path) -> dict[str, str]:
    """Hash every deployable file so repeated installs can detect changes."""
    files: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if any(IGNORED("", [part]) for part in relative.parts):
            continue
        if path.is_symlink():
            raise ValueError(f"插件目录不能包含符号链接：{relative}")
        if path.is_file():
            files[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def validate_source(source: Path) -> None:
    """Fail fast when the page or the backend bridge is missing."""
    for relative in REQUIRED_FILES:
        if not (source / relative).is_file():
            raise ValueError(f"插件包缺少文件：{relative}")
    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("id") != PACKAGE_ID:
        raise ValueError(f"部署脚本只处理 {PACKAGE_ID} 插件。")


def _embed_webfonts(dist: Path) -> None:
    """Opaque desktop frames cannot fetch fonts from a Gateway without font CORS headers."""
    stylesheet = dist / "fonts.css"
    css = stylesheet.read_text(encoding="utf-8")
    for font in (dist / "fonts").glob("*.woff2"):
        encoded = base64.b64encode(font.read_bytes()).decode("ascii")
        css = css.replace(f'url("./fonts/{font.name}")', f'url("data:font/woff2;base64,{encoded}")')
    stylesheet.write_text(css, encoding="utf-8")


def install(
    destination: Path,
    *,
    source: Path = SOURCE,
    upgrade: bool = False,
    backup_dir: Path | None = None,
) -> dict[str, object]:
    """Copy the package into ``destination`` with an optional backup."""
    source = source.expanduser().resolve()
    destination = destination.expanduser().absolute()
    if destination.resolve() == source:
        return {"status": "unchanged", "destination": str(destination), "backup": None}
    if source == SOURCE and SHARED_APP.is_dir():
        # Build the marketplace layout from the same sources served standalone.
        # The checked-in plugin contains only host adapters and compatibility entries.
        with tempfile.TemporaryDirectory(prefix="rsi-lab-package-") as assembled:
            package = Path(assembled) / PACKAGE_ID
            shutil.copytree(source, package, ignore=IGNORED)
            shutil.copytree(SHARED_APP / "tools", package / "tools", dirs_exist_ok=True, ignore=IGNORED)
            shutil.copytree(SHARED_APP / "config", package / "config", dirs_exist_ok=True, ignore=IGNORED)
            shutil.copytree(SHARED_APP / "static", package / "frontend/dist", dirs_exist_ok=True, ignore=IGNORED)
            _embed_webfonts(package / "frontend/dist")
            (package / BUNDLED_RECORDS).write_bytes(SHARED_RECORDS.read_bytes())
            shutil.copyfile(SHARED_APP.parent / "application/assistant_store.py", package / BUNDLED_ASSISTANT)
            shutil.copyfile(SHARED_APP.parent / "application/assistant_service.py", package / BUNDLED_SERVICE)
            return install(destination, source=package, upgrade=upgrade, backup_dir=backup_dir)
    validate_source(source)
    incoming = package_files(source)
    shared = SHARED_RECORDS.read_bytes() if source == SOURCE and SHARED_RECORDS.is_file() else None
    if shared is not None:
        incoming[BUNDLED_RECORDS] = hashlib.sha256(shared).hexdigest()
    if destination.is_symlink():
        raise ValueError("目标是符号链接，请选择独立的插件安装目录。")
    if destination.resolve() == source:
        return {"status": "unchanged", "destination": str(destination), "backup": None}
    if destination.exists():
        if not destination.is_dir():
            raise ValueError(f"安装目标须为目录：{destination}")
        installed = package_files(destination)
        # Configuration belongs to this installed instance, not the release.
        if "config.yaml" in installed:
            incoming["config.yaml"] = installed["config.yaml"]
        if installed == incoming:
            return {"status": "unchanged", "destination": str(destination), "backup": None}
        if not upgrade:
            raise ValueError(f"目标已有不同内容；更新时请加 --upgrade 自动备份：{destination}")
        existing = destination / "extension.yaml"
        if not existing.is_file() or PACKAGE_ID not in existing.read_text(encoding="utf-8"):
            raise ValueError("已有目录不是 CO-RSI插件，拒绝覆盖。")
    backup_dir = (backup_dir or destination.parent / "tmp" / f"{PACKAGE_ID}-backups").expanduser()
    backup_dir = backup_dir.resolve()
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    with tempfile.TemporaryDirectory(prefix=".deploy-", dir=backup_dir) as staging:
        staged = Path(staging) / PACKAGE_ID
        shutil.copytree(source, staged, ignore=IGNORED)
        if shared is not None:
            (staged / BUNDLED_RECORDS).write_bytes(shared)
        if (destination / "config.yaml").is_file():
            shutil.copy2(destination / "config.yaml", staged / "config.yaml")
        if package_files(staged) != incoming:
            raise ValueError("源包在部署过程中变化，请重新运行部署。")
        if destination.exists():
            timestamp = datetime.now(UTC).astimezone()
            backup = backup_dir / f"{PACKAGE_ID}-{timestamp:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"
            destination.replace(backup)
        try:
            staged.replace(destination)
        except OSError:
            if backup is not None:
                backup.replace(destination)
            raise
    return {
        "status": "updated" if backup else "installed",
        "destination": str(destination),
        "backup": str(backup) if backup else None,
    }


def main(*, source: Path = SOURCE, output=None) -> None:
    """Deploy the package and print the restart reminder."""
    parser = argparse.ArgumentParser(description="Deploy the CO-RSI application page.")
    parser.add_argument(
        "--destination",
        type=Path,
        default=Path.home() / ".jiuwenswarm" / "application_plugins" / PACKAGE_ID,
    )
    parser.add_argument("--upgrade", action="store_true", help="备份已有目录后更新页面文件")
    parser.add_argument("--backup-dir", type=Path, help="备份目录，默认放在安装目录旁")
    args = parser.parse_args()
    try:
        result = install(args.destination, source=source, upgrade=args.upgrade, backup_dir=args.backup_dir)
    except (ValueError, OSError) as error:
        parser.exit(1, f"部署失败：{error}\n")
    if output is None:
        output = sys.stdout
    output.write(json.dumps(result, ensure_ascii=False) + "\n")
    logger = logging.Logger(__name__)
    logger.addHandler(logging.StreamHandler(output))
    logger.info("重启 WorkSwarm 后侧边栏会出现「CO-RSI」入口。")


if __name__ == "__main__":
    main()
