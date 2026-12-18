#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""阶段二（ST 门禁）：通过 StCheck 调用 select_st.py --ci-run 审核 ST 报告并上传 replay-st 产物。

主要流程：
1. 在执行前先向 OBS 预置失败状态（{"status": "1"}），防止进程异常退出残留旧状态；
2. 剥离 OBS_AK 与 OBS_SK（保留 GITCODE_TOKEN 供 PR ST 报告核验），设置 CI=true 与 CORSI_REPLAY_MODE=replay；
3. 调用 scripts/select_st.py --ci-run 执行规则/盒带校验、PR ST 报告审计及 ci_smoke 测试；
4. 确保产出 st_report.html 与 st_result.json 并上传至 obs://<OBS_BUCKET>/<REPO_NAME>/replay-st/<PR_ID>/。

环境变量：
- 必填：PR_ID、REPO_OWNER、REPO_NAME、GITCODE_TOKEN（未传 --skip-pr-check 时）、
        OBS_BUCKET/OBS_ENDPOINT/OBS_AK/OBS_SK（未传 --skip-upload 时）
- 可选：GITCODE_API_BASE、PR_BASE_SHA

输出产物：obs://<OBS_BUCKET>/<REPO_NAME>/replay-st/<PR_ID>/{st_result.json, st_report.html}
示例：python scripts/cicd/check_st.py
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

try:
    import common
except ModuleNotFoundError:
    from scripts.cicd import common

LOG = common.LOG

DEFAULT_ROOT = Path(__file__).resolve().parents[2]
OBS_TYPE = "replay-st"
RESULT_FILENAME = "st_result.json"
HTML_FILENAME = "st_report.html"


# ---- 1. ST 门禁检查器 ----


class StCheck:
    """封装 select_st.py --ci-run 的环境隔离与 replay-st OBS 产物发布。"""

    def __init__(self, root: Path = DEFAULT_ROOT) -> None:
        self.root = root.resolve()

    @staticmethod
    def _unlink_if_exists(path: Path | None) -> None:
        if path is not None and path.is_file():
            path.unlink()

    def _build_command(self, repo: common.RepoContext, args: argparse.Namespace) -> list[str]:
        args.html.parent.mkdir(parents=True, exist_ok=True)
        args.junitxml.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            sys.executable,
            str(self.root / "scripts" / "select_st.py"),
            "--ci-run",
            "--repo",
            repo.full_name,
            "--pr",
            str(repo.pr_id),
            "--api-base",
            repo.api_base,
            "--html",
            str(args.html),
            "--junitxml",
            str(args.junitxml),
        ]
        base_ref = args.base or os.environ.get("PR_BASE_SHA", "").strip()
        if base_ref:
            cmd.extend(["--base", base_ref])
        if args.head:
            cmd.extend(["--head", args.head])
        if args.skip_cassettes:
            cmd.append("--skip-cassettes")
        if args.skip_pr_check:
            cmd.append("--skip-pr-check")
        return [*cmd, "--", f"--timeout={args.timeout}"]

    def execute(self, args: argparse.Namespace) -> int:
        """运行 ST 门禁检查并在 finally 中确保回传状态与 HTML 报告。"""
        try:
            repo = common.RepoContext.from_env(pr_id_override=args.pr_id, require_token=not args.skip_pr_check)
            obs_client = None if args.skip_upload else common.ObsClient.from_env(require_credentials=True)
        except ValueError as exc:
            LOG.error("StCheck config failed: %s", exc)
            return 1

        if obs_client is not None and not args.skip_upload:
            try:
                obs_client.upload_json(repo, OBS_TYPE, RESULT_FILENAME, {"status": "1"})
            except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError) as exc:
                LOG.error("Failed to initialize ST status on OBS: %s", exc)
                return 1

        self._unlink_if_exists(args.html)
        self._unlink_if_exists(args.junitxml)

        child_env = common.sanitized_env(
            "OBS_AK",
            "OBS_SK",
            "PYTEST_ADDOPTS",
            extra={
                "PYTHONPATH": f"{self.root / 'src'}:{self.root}",
                "CI": "true",
                "CORSI_REPLAY_MODE": "replay",
            },
        )
        rc = 1
        try:
            cmd = self._build_command(repo, args)
            rc = subprocess.run(cmd, cwd=self.root, env=child_env, check=False).returncode
            if not args.html.is_file():
                LOG.error("Missing ST HTML report: %s", args.html)
                rc = rc or 1
        finally:
            rc = common.ObsClient.publish_test_artifacts(
                obs_client,
                repo,
                OBS_TYPE,
                html_path=args.html,
                result_filename=RESULT_FILENAME,
                passed=(rc == 0),
                local_dir=args.local_dir,
                skip_upload=args.skip_upload,
            )
        LOG.info("st check %s (rc=%d)", "PASSED" if rc == 0 else "FAILED", rc)
        return rc

    @classmethod
    def run(cls, argv: Sequence[str] | None = None) -> int:
        """解析 CLI 参数并执行 StCheck。"""
        common.configure_cli_logging()
        args = _build_parser().parse_args(argv)
        return cls(root=args.root).execute(args)


# ---- 2. 主入口 ----


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="仓库根目录")
    parser.add_argument("--pr-id", type=int, help="覆盖 PR_ID 环境变量")
    parser.add_argument("--local-dir", type=Path, help="可选本地镜像根目录（按 OBS 目录层级写入）")
    parser.add_argument("--skip-upload", action="store_true", help="仅写本地产物，不调用 obsutil 上传")
    parser.add_argument("--html", type=Path, default=Path("outputs") / HTML_FILENAME, help="pytest HTML 报告路径")
    parser.add_argument("--junitxml", type=Path, default=Path("outputs/st_result.xml"), help="JUnit XML 路径")
    parser.add_argument("--base", help="Git 基线引用（覆盖 PR_BASE_SHA）")
    parser.add_argument("--head", help="Git 目标引用")
    parser.add_argument("--timeout", type=int, default=120, help="ci_smoke 单测超时时间（秒）")
    parser.add_argument("--skip-cassettes", action="store_true", help="跳过回放盒带离线校验（转发给 select_st.py）")
    parser.add_argument("--skip-pr-check", action="store_true", help="跳过远端 PR ST 报告审核（仅跑规则与 smoke）")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """脚本主入口。"""
    return StCheck.run(argv)


if __name__ == "__main__":
    sys.exit(main())
