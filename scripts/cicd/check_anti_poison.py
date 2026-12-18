#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""阶段二（防投毒检查）：通过 AntiPoisonCheck 触发并轮询 openLiBing 防投毒扫描，上传 anti_poison.json。

主要流程：
1. AntiPoisonCheck 从环境变量读取 APIG 地址、项目名与认证信息；
2. submit_scan 调用 POST {prefix}/action-pr/scan 提交 PR 链接获取 scanId；
3. wait_for_result 轮询 POST {prefix}/action-pr/query-status 获取 isPass 与报告链接；
4. 由 BaseCheck 基类生成 anti_poison.json 上传至 OBS，并返回 0 或 1。

环境变量：
- 必填：PR_ID、REPO_OWNER、REPO_NAME、OPENLIBING_APIG_URL、OPENLIBING_REGION、OPENLIBING_AK、
        OPENLIBING_SK、OPENLIBING_PROJECT_NAME（未传 --skip-upload 时另需 OBS_*）
- 可选：OPENLIBING_SECURITY_TOKEN、ANTI_POISON_PREFIX、PLATFORM_DOMAIN、ANTI_POISON_RULE、
        ANTI_POISON_POLL_INTERVAL（默认 10s）、ANTI_POISON_TIMEOUT（默认 1800s）

输出产物：obs://<OBS_BUCKET>/<REPO_NAME>/anti_poison/<PR_ID>/anti_poison.json
示例：python scripts/cicd/check_anti_poison.py
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Sequence

import common

DEFAULT_PREFIX = "/openlibing-anti-poison"
DEFAULT_PLATFORM_DOMAIN = "https://gitcode.com"
DEFAULT_RULE = "Python"
DEFAULT_POLL_INTERVAL = 10.0
DEFAULT_TIMEOUT = 1800.0


# ---- 1. 防投毒检查器 ----


class AntiPoisonCheck(common.BaseCheck):
    """通过 openLiBing APIG V11 客户端触发并轮询 PR 防投毒扫描。"""

    obs_type = "anti_poison"
    result_filename = "anti_poison.json"
    require_gitcode_token = False
    description = __doc__

    @staticmethod
    def submit_scan(
        apig: common.ApigV11Client,
        *,
        scan_url: str,
        project_name: str,
        pr_url: str,
        rule: str,
    ) -> str:
        """提交防投毒扫描任务并返回 scanId。"""
        created = apig.request_json(
            "POST",
            scan_url,
            payload={"projectName": project_name, "prUrl": pr_url, "rule": rule},
            headers={"x-stage": "RELEASE"},
        )
        if created.get("code") != 200 or not isinstance(created.get("result"), dict):
            raise RuntimeError(f"anti-poison scan create failed: {created}")
        scan_id = str(created["result"].get("scanId") or "").strip()
        if not scan_id:
            raise RuntimeError(f"anti-poison response missing scanId: {created}")
        return scan_id

    @staticmethod
    def wait_for_result(
        apig: common.ApigV11Client,
        *,
        status_url: str,
        scan_id: str,
        interval: float,
        timeout: float,
    ) -> tuple[bool, str | None, str]:
        """轮询扫描状态直至结束或超时。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(interval)
            data = apig.request_json(
                "POST",
                status_url,
                payload={"scanId": scan_id},
                headers={"x-stage": "RELEASE"},
            )
            if data.get("code") != 200:
                raise RuntimeError(f"anti-poison query-status failed: {data.get('msg') or data}")
            result = data.get("result")
            if isinstance(result, dict) and result:
                passed = result.get("isPass") is True
                report_url = result.get("url") if isinstance(result.get("url"), str) else None
                return passed, report_url, "completed"
        raise TimeoutError(f"anti-poison scan {scan_id} timed out after {timeout}s")

    def execute(
        self,
        repo: common.RepoContext,
        args: argparse.Namespace,
        obs_client: common.ObsClient | None,
    ) -> common.CheckResult:
        del args, obs_client
        apig_url = common.require_env("OPENLIBING_APIG_URL").rstrip("/")
        project_name = common.require_env("OPENLIBING_PROJECT_NAME")
        prefix = (os.environ.get("ANTI_POISON_PREFIX") or DEFAULT_PREFIX).strip().rstrip("/")
        domain = (os.environ.get("PLATFORM_DOMAIN") or DEFAULT_PLATFORM_DOMAIN).strip().rstrip("/")
        rule = os.environ.get("ANTI_POISON_RULE", DEFAULT_RULE).strip() or DEFAULT_RULE
        interval = common.parse_float_env("ANTI_POISON_POLL_INTERVAL", DEFAULT_POLL_INTERVAL)
        timeout = common.parse_float_env("ANTI_POISON_TIMEOUT", DEFAULT_TIMEOUT)

        apig = common.ApigV11Client.from_openlibing_env()
        pr_url = f"{domain}/{repo.full_name}/pull/{repo.pr_id}"
        scan_id = self.submit_scan(
            apig,
            scan_url=f"{apig_url}{prefix}/action-pr/scan",
            project_name=project_name,
            pr_url=pr_url,
            rule=rule,
        )
        passed, report_url, detail = self.wait_for_result(
            apig,
            status_url=f"{apig_url}{prefix}/action-pr/query-status",
            scan_id=scan_id,
            interval=interval,
            timeout=timeout,
        )
        payload: dict[str, object] = {"scan_id": scan_id, "detail": detail}
        if report_url:
            payload["url"] = report_url
        return common.CheckResult(passed=passed, summary=f"scan_id={scan_id}", payload=payload)


# ---- 2. 主入口 ----


def main(argv: Sequence[str] | None = None) -> int:
    """脚本主入口。"""
    return AntiPoisonCheck().run(argv)


if __name__ == "__main__":
    sys.exit(main())
