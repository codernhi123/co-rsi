# CI/CD 流水线脚本说明

本目录维护仓库内置的 CI/CD 三阶段面向对象 Python 脚本，所有仓库名、OBS 桶名、Endpoint、Token 与扫描规则均由流水线环境变量注入，仓内保持零硬编码。CI 平台仅保留准备环境（如 `uv sync`）与调用对应 Python 脚本的少量指令；`select_ut.py` 与 `select_st.py` 作为本地开发共用的核心选测引擎保留在 `scripts/` 根目录，由本目录的 `check_ut.py` 与 `check_st.py` 封装其 CI 环境变量隔离及 OBS 上传契约。

> 权限建议：阶段三 `get_label.py` 涉及写回 PR 评论和 CI 标签，应在受保护的目标分支（如 `develop`）检出版本上执行，避免直接运行来自 PR 分支的改动；`codecheck`、`blacklist`、`anti_poison` 与 `sca` 由现有社区/openLiBing 公共流水线任务执行，其 OBS 产物（`<bucket>/<repo>/{codecheck,blacklist,anti_poison,sca}/<pr_id>/*.json`）仍由 `get_label.py` 统一兼容读取汇总。

## 三阶段脚本与核心类

| 阶段 | 脚本 | 核心类 | 作用 | PR / OBS 产出 |
| :--- | :--- | :--- | :--- | :--- |
| 阶段一 | `create_label.py` | `PrLabelInitializer` | 清理旧结果标签，添加 `ci-running` 并评论启动提示 | PR 标签与启动评论 |
| 阶段一 | `check_issue_link.py` | `IssueLinkCheck` | 检查 PR 是否已关联 Issue（可选校验正文引用） | `issue_linked/<PR_ID>/issue_linked.json` |
| 阶段一 | `check_pr_size.py` | `PrSizeCheck` | 统计 PR 改动文件数与新增代码行数（默认忽略 lock 文件与 `docs/`、`.agents/agent-docs/`） | `pr_size/<PR_ID>/pr_size.json` |
| 阶段二 | `check_ut.py` | `UtCheck` | 剥离敏感凭证运行 `select_ut.py --ci-run` 并同步报告 | `ut/<PR_ID>/{ut_result.json,unit_test_report.html}` |
| 阶段二 | `check_st.py` | `StCheck` | 剥离 OBS 密钥运行 `select_st.py --ci-run` 并同步报告 | `replay-st/<PR_ID>/{st_result.json,st_report.html}` |
| 阶段二 | `check_ruff.py` | `RuffCheck` | 运行非重叠 Ruff 规则，仅在违例时生成并上传报告 | `ruff_codecheck/<PR_ID>/ruff_codecheck.md`（仅失败） |
| 阶段三 | `get_label.py` | `LabelAggregator` | 汇总各阶段 OBS 产物，评论 11 项结果表并打最终标签 | PR 汇总表、`ci-successful` / `ci-failed` |
| 公共库 | `common.py` | `BaseCheck` / `ObsClient` / `GitCodeClient` | 环境变量解析、OBS 传输、GitCode v5 与检查基类 | 供上述脚本内部复用 |

## 常用环境变量

| 变量名 | 用途 | 适用脚本 |
| :--- | :--- | :--- |
| `PR_ID` | PR 编号（正整数） | 全部脚本 |
| `REPO_OWNER` / `REPO_NAME` | 仓库属主与仓库名（也可用 `REPO=<owner>/<repo>`） | 全部脚本 |
| `GITCODE_TOKEN` | GitCode API v5 访问凭证 | `create_label.py`、`check_issue_link.py`、`check_pr_size.py`、`check_st.py`、`get_label.py` |
| `OBS_BUCKET` / `OBS_ENDPOINT` | OBS 桶名与终端节点，产物路径 `<bucket>/<repo>/<type>/<pr_id>/` | 除 `create_label.py` 外全部 |
| `OBS_AK` / `OBS_SK` | `obsutil` 上传/下载凭证 | 除 `create_label.py` 外全部 |
