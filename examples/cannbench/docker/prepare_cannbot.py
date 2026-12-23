"""Fetch pinned public CANNBot assets and build their read-only query index.

Build-time only: never run installers or download dependencies inside an Agent
session. Upstream source, Skills, licenses and governance remain unchanged.
"""

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path


def prepare(lock_path, destination):
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("Git is required to prepare pinned CANNBot assets")
    lock = json.loads(Path(lock_path).read_text(encoding="utf-8"))
    root = Path(destination)
    root.mkdir(parents=True, exist_ok=False)
    for name, source in lock.items():
        target = root / name
        subprocess.run([git, "init", "--quiet", str(target)], check=True)
        for cmd_args in (
            ["remote", "add", "origin", source["url"]],
            ["fetch", "--quiet", "--depth", "1", "origin", source["commit"]],
            ["checkout", "--quiet", "--detach", "FETCH_HEAD"],
        ):
            subprocess.run([git, "-C", str(target), *cmd_args], check=True)
        actual = subprocess.check_output([git, "-C", str(target), "rev-parse", "HEAD"], text=True).strip()
        if actual != source["commit"]:
            raise ValueError(f"CANNBot revision mismatch: {name}")
    stage = root / "cannbot/plugins-official/ops-perf-optimize/skills"
    for role in ("analysis", "implementation"):
        if not (stage / f"ops-perf-{role}/SKILL.md").is_file():
            raise ValueError(f"CANNBot stage missing: {role}")
    query = root / "knowledge/.agents/skills/knowledge-query/scripts"
    for cmd_args in (["build"], ["verify", "--level", "full"]):
        subprocess.run(
            [sys.executable, str(query / "knowledge_index.py"), "--knowledge-root", str(root / "knowledge"), *cmd_args],
            check=True,
        )
    subprocess.run(
        [
            sys.executable,
            str(query / "knowledge_query.py"),
            "--knowledge-root",
            str(root / "knowledge"),
            "discover",
            "--json",
        ],
        check=True,
    )
    # Used by runtime preflight and archived as a small task resource identity.
    (root / "manifest.json").write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    for path in root.rglob("*"):
        if not path.is_symlink():
            path.chmod(0o555 if path.is_dir() or path.stat().st_mode & 0o111 else 0o444)
    root.chmod(0o555)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lock", required=True)
    parser.add_argument("--destination", required=True)
    args = parser.parse_args()
    prepare(args.lock, args.destination)
