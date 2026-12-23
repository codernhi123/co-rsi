"""Read committed game rollouts for the selected snapshot; never run a game on GET."""

import gzip
import hashlib
import json
from pathlib import Path


def selected(archive):
    return (
        archive.get("selected_version")
        or (archive.get("result") or {}).get("selected_version")
        or archive.get("group_selected_version")
        or (archive.get("evolution_tree") or {}).get("selected_version")
    )


def find(run_dir, snapshot):
    if not snapshot or not isinstance(snapshot, str) or any(c not in "0123456789abcdef" for c in snapshot):
        return None
    root = Path(run_dir).resolve()
    matches = []
    for path in (root / "game-rollouts" / snapshot).glob("*/manifest.json"):
        try:
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                continue
            value = json.loads(path.read_bytes())
            if (
                value.get("snapshot_id") == snapshot
                and value.get("complete") is True
                and value.get("schema_version") in (1, 2)
            ):
                matches.append((path, value))
        except (OSError, ValueError):
            continue
    if not matches:
        return None
    return max(matches, key=lambda pair: (pair[1].get("purpose") == "showcase", pair[0].stat().st_mtime_ns))


def status(run_dir, archive):
    snapshot = selected(archive)
    match = find(run_dir, snapshot) if run_dir else None
    if not match and not (run_dir and (Path(run_dir) / "game-rollouts").is_dir()):
        return None
    value = dict(
        snapshot_id=snapshot,
        ready=bool(match),
        game_id=match[1]["game_id"] if match else None,
        seed=match[1].get("seed") if match else None,
    )
    if match and (match[1].get("purpose") or match[1].get("split")):
        value.update(purpose=match[1].get("purpose"), split=match[1].get("split"))
    return value


def replay(core, root, name, expected_snapshot):
    detail = core.describe_run(root, name)
    metadata = detail.get("game_replay")
    if not metadata or not metadata["ready"]:
        raise core.LabError("GAME_REPLAY_PENDING", "当前最佳版本尚无已完成的对局回放")
    if expected_snapshot and expected_snapshot != metadata["snapshot_id"]:
        raise core.LabError("GAME_VERSION_CHANGED", "最佳版本已更新，请刷新详情")
    match = find(Path(detail["run_dir"]), metadata["snapshot_id"])
    if not match:
        raise core.LabError("GAME_REPLAY_PENDING", "回放正在更新，请稍后重试")
    manifest, value = match
    name = "replay.json.gz" if value["schema_version"] == 2 else "replay.html"
    path = manifest.parent / name
    if path.is_symlink() or not path.resolve().is_relative_to(Path(detail["run_dir"]).resolve()):
        raise core.LabError("GAME_REPLAY_INVALID", "回放路径无效")
    expected = value["files"][name]
    if path.stat().st_size > 32 * 1024 * 1024:
        raise core.LabError("GAME_REPLAY_INVALID", "回放超过展示大小上限")
    data = path.read_bytes()
    if len(data) != expected["bytes"] or hashlib.sha256(data).hexdigest() != expected["sha256"]:
        raise core.LabError("GAME_REPLAY_INVALID", "回放内容校验失败")
    if value["schema_version"] == 2:
        import io

        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
                raw = stream.read(32 * 1024 * 1024 + 1)
            if len(raw) > 32 * 1024 * 1024:
                raise ValueError("Replay exceeds display limit")
            payload = json.dumps(json.loads(raw)).replace("<", "\\u003c")
            html = '<script id="data" type="application/json">' + payload + "</script>"
        except (OSError, EOFError, ValueError) as error:
            raise core.LabError("GAME_REPLAY_INVALID", "回放压缩数据无效") from error
    else:
        html = data.decode("utf-8")
    return dict(success=True, **metadata, html=html)
