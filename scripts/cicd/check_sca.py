#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""阶段二（开源合规检查）：通过 ScaCheck 触发并轮询 openLiBing PR SCA 扫描，上传 sca.json。

主要流程：
1. ScaCheck 从环境变量读取 APIG 地址、项目名与认证信息；
2. submit_scan 调用 POST {prefix}/scan/pr 提交 PR 链接创建扫描任务；
3. wait_for_result 轮询 GET {prefix}/scan/result?scanId=...，仅当任务成功且 unconfirmedFileNum == 0 时判为通过；
4. 由 BaseCheck 基类生成 sca.json 上传至 OBS，并返回 0 或 1。

环境变量：
- 必填：PR_ID、REPO_OWNER、REPO_NAME、OPENLIBING_APIG_URL、OPENLIBING_REGION、OPENLIBING_AK、
        OPENLIBING_SK、OPENLIBING_PROJECT_NAME（未传 --skip-upload 时另需 OBS_*）
- 可选：OPENLIBING_SECURITY_TOKEN、SCA_PREFIX、PLATFORM_DOMAIN、SCA_POLL_INTERVAL（默认 10s）、
        SCA_TIMEOUT（默认 1800s）

输出产物：obs://<OBS_BUCKET>/<REPO_NAME>/sca/<PR_ID>/sca.json
示例：python scripts/cicd/check_sca.py
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import time
from collections.abc import Sequence

import common

DEFAULT_PREFIX = "/action-api"
DEFAULT_PLATFORM_DOMAIN = "https://gitcode.com"
DEFAULT_POLL_INTERVAL = 10.0
DEFAULT_TIMEOUT = 1800.0


# ---- 1. 开源合规（SCA）检查器 ----


class ScaCheck(common.BaseCheck):
    """通过 openLiBing APIG V11 客户端触发并轮询 PR SCA 开源合规扫描。"""

    obs_type = "sca"
    result_filename = "sca.json"
    require_gitcode_token = False
    description = __doc__

    @staticmethod
    def _parse_unconfirmed_count(raw: object) -> int | None:
        if raw is None or isinstance(raw, bool):
            return None
        try:
            numeric = float(str(raw).strip())
        except ValueError:
            return None
        if not math.isfinite(numeric) or numeric < 0:
            return None
        return int(numeric)

    @staticmethod
    def submit_scan(
        apig: common.ApigV11Client,
        *,
        create_url: str,
        project_name: str,
        pr_url: str,
    ) -> str:
        """创建 SCA 扫描任务并返回 scanId。"""
        created = apig.request_json(
            "POST",
            create_url,
            payload={"prUrl": pr_url, "projectName": project_name},
            headers={"x-stage": "RELEASE"},
        )
        if created.get("code") != 200 or not created.get("data"):
            raise RuntimeError(f"sca create task failed: {created}")
        return str(created["data"]).strip()

    @classmethod
    def wait_for_result(
        cls,
        apig: common.ApigV11Client,
        *,
        result_url_base: str,
        scan_id: str,
        interval: float,
        timeout: float,
    ) -> tuple[bool, int | None, str | None, str]:
        """轮询 SCA 扫描结果直至终态或超时（无法解析未确认文件数时按失败处理）。"""
        deadline = time.monotonic() + timeout
        query_url = f"{result_url_base}{scan_id}"
        while time.monotonic() < deadline:
            time.sleep(interval)
            data = apig.request_json("GET", query_url, headers={"x-stage": "RELEASE"})
            if data.get("code") != 200:
                raise RuntimeError(f"sca result query failed: {data.get('msg') or data}")
            terminal = data.get("data")
            if not isinstance(terminal, dict):
                continue
            state = str(terminal.get("state") or "").strip().lower()
            if state not in {"success", "failure"}:
                continue
            report_url = terminal.get("prResult") if isinstance(terminal.get("prResult"), str) else None
            if state == "failure":
                return False, None, report_url, "scan task state=failure"
            # 严格闭环：无法解析 unconfirmedFileNum 时视为未通过，防止异常响应放行。
            unconfirmed = cls._parse_unconfirmed_count(terminal.get("unconfirmedFileNum"))
            passed = unconfirmed == 0
            return passed, unconfirmed, report_url, f"unconfirmedFileNum={unconfirmed}"
        raise TimeoutError(f"SCA scan {scan_id} timed out after {timeout}s")

    def execute(
        self,
        repo: common.RepoContext,
        args: argparse.Namespace,
        obs_client: common.ObsClient | None,
    ) -> common.CheckResult:
        del args, obs_client
        apig_url = common.require_env("OPENLIBING_APIG_URL").rstrip("/")
        project_name = common.require_env("OPENLIBING_PROJECT_NAME")
        prefix = (os.environ.get("SCA_PREFIX") or DEFAULT_PREFIX).strip().rstrip("/")
        domain = (os.environ.get("PLATFORM_DOMAIN") or DEFAULT_PLATFORM_DOMAIN).strip().rstrip("/")
        interval = common.parse_float_env("SCA_POLL_INTERVAL", DEFAULT_POLL_INTERVAL)
        timeout = common.parse_float_env("SCA_TIMEOUT", DEFAULT_TIMEOUT)

        apig = common.ApigV11Client.from_openlibing_env()
        pr_url = f"{domain}/{repo.full_name}/pull/{repo.pr_id}"
        scan_id = self.submit_scan(
            apig,
            create_url=f"{apig_url}{prefix}/scan/pr",
            project_name=project_name,
            pr_url=pr_url,
        )
        passed, unconfirmed, report_url, detail = self.wait_for_result(
            apig,
            result_url_base=f"{apig_url}{prefix}/scan/result?scanId=",
            scan_id=scan_id,
            interval=interval,
            timeout=timeout,
        )
        payload: dict[str, object] = {
            "scan_id": scan_id,
            "unconfirmed": unconfirmed,
            "detail": detail,
        }
        if report_url:
            payload["url"] = report_url
        return common.CheckResult(passed=passed, summary=f"scan_id={scan_id}, {detail}", payload=payload)


# ---- 2. 主入口 ----


def main(argv: Sequence[str] | None = None) -> int:
    """脚本主入口。"""
    return ScaCheck().run(argv)


if __name__ == "__main__":
    sys.exit(main())
