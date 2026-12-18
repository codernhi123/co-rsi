#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""阶段二（结果桥接）：通过 CheckResultUploader 把平台内置检查插件（如 codecheck）结果标准化上传到 OBS。

主要流程：
1. CheckResultUploader.from_args 合并 CLI 参数与 CHECK_TYPE / CHECK_STATUS 等环境变量；
2. 将 pass/success/0 等状态值归一化为 "0" 或 "1"；
3. upload 写入 {CHECK_TYPE}.json 并上传到 OBS 对应前缀，供 get_label.py 汇总。

环境变量：
- 必填：PR_ID、REPO_OWNER、REPO_NAME、CHECK_TYPE、CHECK_STATUS（未传 --skip-upload 时另需 OBS_*）
- 可选：CHECK_URL、CHECK_MESSAGE

输出产物：obs://<OBS_BUCKET>/<REPO_NAME>/<CHECK_TYPE>/<PR_ID>/<CHECK_TYPE>.json
示例：python scripts/cicd/upload_check_result.py --type codecheck --status 0
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import common

LOG = common.LOG
_PASS_TOKENS = {"0", "pass", "passed", "success", "succeeded", "ok", "true"}


# ---- 1. 结果桥接上传器 ----


class CheckResultUploader:
    """将 CI 平台内置插件的检查状态标准化为 JSON 并上传到 OBS。"""

    def __init__(
        self,
        repo: common.RepoContext,
        *,
        check_type: str,
        passed: bool,
        url: str = "",
        message: str = "",
        obs_client: common.ObsClient | None = None,
    ) -> None:
        self.repo = repo
        self.check_type = check_type
        self.passed = passed
        self.url = url
        self.message = message
        self.obs_client = obs_client

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> CheckResultUploader:
        """从命令行参数与环境变量构造上传器。"""
        repo = common.RepoContext.from_env(pr_id_override=args.pr_id, require_token=False)
        obs_client = None if args.skip_upload else common.ObsClient.from_env(require_credentials=True)

        check_type = (args.check_type or os.environ.get("CHECK_TYPE") or "").strip()
        if not check_type:
            raise ValueError("CHECK_TYPE environment variable (or --type) is required")
        raw_status = (args.check_status or os.environ.get("CHECK_STATUS") or "").strip()
        if not raw_status:
            raise ValueError("CHECK_STATUS environment variable (or --status) is required")

        return cls(
            repo,
            check_type=check_type,
            passed=raw_status.lower() in _PASS_TOKENS,
            url=(args.check_url or os.environ.get("CHECK_URL") or "").strip(),
            message=(args.check_message or os.environ.get("CHECK_MESSAGE") or "").strip(),
            obs_client=obs_client,
        )

    def upload(self, *, local_dir: Path | None = None, skip_upload: bool = False) -> Path:
        """构建标准化 payload 并上传到 OBS（或仅写入本地文件）。"""
        payload: dict[str, object] = {"status": common.normalize_status_flag(self.passed)}
        if self.url:
            payload["url"] = self.url
        if self.message:
            payload["message"] = self.message

        filename = f"{self.check_type}.json"
        if self.obs_client is not None:
            path = self.obs_client.upload_json(
                self.repo,
                self.check_type,
                filename,
                payload,
                local_dir=local_dir,
                skip_upload=skip_upload,
            )
        else:
            path = common.ObsClient.write_local_json(
                self.repo,
                self.check_type,
                filename,
                payload,
                local_dir=local_dir,
            )
        LOG.info("Uploaded %s result: %s", self.check_type, payload["status"])
        return path


# ---- 2. 主入口 ----


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr-id", type=int, help="覆盖 PR_ID 环境变量")
    parser.add_argument("--type", dest="check_type", help="覆盖 CHECK_TYPE（如 codecheck）")
    parser.add_argument("--status", dest="check_status", help="覆盖 CHECK_STATUS（如 0/pass/failed）")
    parser.add_argument("--url", dest="check_url", help="覆盖 CHECK_URL 报告链接")
    parser.add_argument("--message", dest="check_message", help="覆盖 CHECK_MESSAGE 说明")
    parser.add_argument("--local-dir", type=Path, help="可选本地镜像根目录（按 OBS 目录层级写入）")
    parser.add_argument("--skip-upload", action="store_true", help="仅写本地结果，不调用 obsutil 上传")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """脚本主入口。"""
    common.configure_cli_logging()
    args = _build_parser().parse_args(argv)
    try:
        uploader = CheckResultUploader.from_args(args)
        uploader.upload(local_dir=args.local_dir, skip_upload=args.skip_upload)
        return 0
    except (ValueError, RuntimeError, OSError) as exc:
        LOG.error("upload_check_result failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
