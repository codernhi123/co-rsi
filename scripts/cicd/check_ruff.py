#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""阶段二（Ruff 静态检查）：通过 RuffCheck 运行非重叠 Ruff 规则，仅在有违例时生成并上传报告。

主要流程：
1. 若开启 OBS 或 --local-dir 同步，先清理上次残留的 ruff_codecheck.md；
2. 对测试代码（F821,F823,F811,F401,B,S110,S112,TRY203,PT012）与生产代码（F821,F823,TID251）分别执行 ruff check；
3. 全通过则不产出报告并返回 0；若存在违例或工具错误，写 Markdown 报告并上传至 OBS 后返回 1/2。

环境变量：
- 单独本地校验：无需任何环境变量（python scripts/cicd/check_ruff.py --report ./ruff_codecheck.md）
- CI OBS 同步（可选，全部齐备且未传 --skip-upload 时启用）：PR_ID、REPO_OWNER、REPO_NAME、
  OBS_BUCKET、OBS_ENDPOINT、OBS_AK、OBS_SK

输出产物：存在违例时写入报告路径，并上传 obs://<OBS_BUCKET>/<REPO_NAME>/ruff_codecheck/<PR_ID>/ruff_codecheck.md
示例：python scripts/cicd/check_ruff.py --report ./ruff_codecheck.md
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

try:
    from scripts.cicd import common
except ModuleNotFoundError:
    import common

LOG = common.LOG
OUT_LOG = common.OUT_LOG

DEFAULT_ROOT = Path(__file__).resolve().parents[2]
OBS_TYPE = "ruff_codecheck"
REPORT_FILENAME = "ruff_codecheck.md"

PROD_PATHS = ("corsi", "plugins", "scripts")
PROD_RULES = ("F821", "F823", "TID251")
TEST_PATHS = ("tests/unit_tests", "tests/system_tests", "tests/support")
TEST_RULES = ("F821", "F823", "F811", "F401", "B", "S110", "S112", "TRY203", "PT012")
_CONCISE_RE = re.compile(r"^.+?:\d+:\d+:\s+.+$")


# ---- 1. Ruff 检查器 ----


class RuffCheck:
    """运行 CI 非重叠 Ruff 规则（与 openLiBing CodeCheck 互补），仅失败时生成并同步报告。"""

    def __init__(self, root: Path = DEFAULT_ROOT) -> None:
        self.root = root.resolve()

    @staticmethod
    def find_ruff() -> str:
        """优先从当前 Python 同目录定位 ruff，回退至 PATH。"""
        sibling = Path(sys.executable).with_name("ruff")
        if sibling.is_file():
            return str(sibling)
        executable = shutil.which("ruff")
        if executable is None:
            raise FileNotFoundError("ruff executable not found")
        return str(Path(executable).absolute())

    def run_scope(self, ruff: str, paths: tuple[str, ...], rules: tuple[str, ...]) -> tuple[int, list[str], str]:
        """对存在的工作区路径执行指定规则集的 ruff check。"""
        targets = [rel for rel in paths if (self.root / rel).exists()]
        if not targets:
            return 0, [], ""
        result = subprocess.run(
            [ruff, "check", "--no-fix", "--output-format=concise", "--select", ",".join(rules), "--", *targets],
            cwd=self.root,
            env=common.sanitized_env("OBS_AK", "OBS_SK", "GITCODE_TOKEN"),
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            return 0, [], ""
        if result.returncode == 1:
            issues = [line for line in result.stdout.splitlines() if _CONCISE_RE.match(line)]
            return 1, issues, "" if issues else (result.stdout or result.stderr).strip()
        return result.returncode, [], (result.stderr or result.stdout).strip()

    @staticmethod
    def render_markdown_report(prod_issues: list[str], test_issues: list[str], errors: list[str]) -> str:
        """将违例与执行错误渲染为简洁 Markdown 报告。"""
        total = len(prod_issues) + len(test_issues)
        lines = [
            "# Ruff Codecheck Report",
            "",
            f"检测到 {total} 处违例（测试规则：`{','.join(TEST_RULES)}`；生产规则：`{','.join(PROD_RULES)}`）。",
        ]
        sections = (
            (f"Tests (`{','.join(TEST_RULES)}`)", test_issues),
            (f"Production (`{','.join(PROD_RULES)}`)", prod_issues),
            ("Tool Errors", errors),
        )
        for title, items in sections:
            if not items:
                continue
            lines.extend(["", f"## {title}", "", "```text", *items, "```"])
        lines.extend(["", "本地复现：`uv run python scripts/cicd/check_ruff.py`", ""])
        return "\n".join(lines)

    @staticmethod
    def _write_report(report_path: Path | None, content: str) -> None:
        if report_path is None:
            return
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(content, encoding="utf-8")

    def check_repository(self, *, report_path: Path | None = None) -> int:
        """校验仓库；仅存在违例或工具故障时写入 report_path，干净通过则删除旧报告。"""
        if report_path is not None and report_path.exists():
            report_path.unlink()
        try:
            ruff = self.find_ruff()
        except FileNotFoundError as exc:
            self._write_report(report_path, self.render_markdown_report([], [], [str(exc)]))
            OUT_LOG.error("Ruff CI check failed: %s", exc)
            return 2

        prod_rc, prod_issues, prod_err = self.run_scope(ruff, PROD_PATHS, PROD_RULES)
        test_rc, test_issues, test_err = self.run_scope(ruff, TEST_PATHS, TEST_RULES)
        errors = [msg for msg in (prod_err, test_err) if msg]
        if max(prod_rc, test_rc) >= 2 or errors:
            self._write_report(report_path, self.render_markdown_report(prod_issues, test_issues, errors))
            OUT_LOG.error("Ruff CI execution failed: %s", "; ".join(errors) or "unknown error")
            return 2
        if not prod_issues and not test_issues:
            OUT_LOG.info("Ruff CI check passed (0 issues)")
            return 0
        self._write_report(report_path, self.render_markdown_report(prod_issues, test_issues, errors))
        for issue in (*test_issues, *prod_issues):
            OUT_LOG.error("%s", issue)
        return 1

    @staticmethod
    def _has_obs_env() -> bool:
        keys = ("OBS_BUCKET", "OBS_ENDPOINT", "OBS_AK", "OBS_SK")
        has_repo = bool(os.environ.get("REPO_OWNER", "").strip()) and bool(
            os.environ.get("REPO_NAME", "").strip() or os.environ.get("REPO", "").strip()
        )
        has_pr = bool(os.environ.get("PR_ID", "").strip())
        return has_repo and has_pr and all(os.environ.get(key, "").strip() for key in keys)

    @classmethod
    def run(cls, argv: Sequence[str] | None = None) -> int:
        """解析 CLI 参数、清理残留报告、运行检查并按需上传至 OBS 或本地镜像目录。"""
        common.configure_cli_logging()
        args = _build_parser().parse_args(argv)
        obs_sync = (not args.skip_upload) and cls._has_obs_env()
        need_repo = obs_sync or (args.local_dir is not None)

        repo: common.RepoContext | None = None
        obs_client: common.ObsClient | None = None
        try:
            if need_repo:
                repo = common.RepoContext.from_env(pr_id_override=args.pr_id, require_token=False)
            if obs_sync:
                obs_client = common.ObsClient.from_env(require_credentials=True)
        except ValueError as exc:
            LOG.error("check_ruff failed: %s", exc)
            return 2

        report_path = args.report
        if report_path is None and (obs_sync or args.local_dir is not None):
            report_path = Path(REPORT_FILENAME)

        if repo is not None and args.local_dir is not None:
            common.ObsClient.delete_local_file(repo, OBS_TYPE, REPORT_FILENAME, local_dir=args.local_dir)
        if repo is not None and obs_client is not None:
            obs_client.delete_file(repo, OBS_TYPE, REPORT_FILENAME)

        checker = cls(root=args.root)
        rc = checker.check_repository(report_path=report_path)

        if report_path is not None and report_path.is_file() and repo is not None:
            try:
                if obs_client is not None:
                    obs_client.publish_file(
                        repo,
                        OBS_TYPE,
                        report_path,
                        local_dir=args.local_dir,
                        skip_upload=args.skip_upload,
                    )
                elif args.local_dir is not None:
                    common.ObsClient.write_local_file(repo, OBS_TYPE, report_path, local_dir=args.local_dir)
            except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError) as exc:
                LOG.error("Failed to publish Ruff report: %s", exc)
                return rc or 1
        return rc


# ---- 2. 主入口 ----


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, help="仅在存在违例或工具错误时写入 Markdown 报告的路径")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="待检查仓库根目录")
    parser.add_argument("--pr-id", type=int, help="覆盖 PR_ID 环境变量")
    parser.add_argument("--local-dir", type=Path, help="可选本地镜像根目录（按 OBS 目录层级写入）")
    parser.add_argument("--skip-upload", action="store_true", help="跳过 obsutil 删除与上传")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """脚本主入口。"""
    return RuffCheck.run(argv)


if __name__ == "__main__":
    sys.exit(main())
