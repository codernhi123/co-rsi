---
name: corsi-release
description: 指导 CO-RSI 日常开发验证出包与正式版本发版（场景分流、版本分支冻结、发版前检查、包与案例归档构建、打标发布及打包后真实验证）。
---

# CO-RSI 打包与发版

维护 CO-RSI 的版本冻结、包与案例归档构建、发包前真实产物验证、打标发布与发后在线复核。具体操作步骤见 [发版流程](references/release-workflow.md)，L1–L6 验收清单见 [打包后真实验证](references/post-build-verification.md)，阶段 2 多场景并发真实闭环见 [真实闭环冒烟场景手册](references/real-smoke-scenarios.md)，历次核对基线与坑点见 [发版核对基线与已知坑点](references/release-history-and-pitfalls.md)。

当前仓库不强制托管 CI Workflow（无 `.gitcode/workflows/` 或 `.github/workflows/` 属预期范围），以本地独立 worktree 与 `scripts/` 下的确定性门禁脚本作为发布放行依据。

## 场景分流（先确认模式再动手）

执行打包、构建或发版操作前，必须先按用户意图分流；若用户未明确是“日常开发验证出包”还是“正式发版本出包”，先向用户确认，**默认不得切换分支、修改版本号或改动 `CHANGELOG.md`**。

| 模式 | 适用场景与边界 | 执行入口 |
| --- | --- | --- |
| **模式 A：日常开发验证出包** | 开发/PR 阶段验证打包内容、安装链路或单场景回归；留在当前开发分支或临时 worktree，保持 `.dev` 版本与 `mode = "develop"`，**不改 `CHANGELOG.md`、不打 Tag、不上传** | 按 [发版流程](references/release-workflow.md) 第 0 节跑 `make preflight`（或离线 `scripts/release_preflight.py`），按需用 `real_smoke_helper.py` 抽跑 1–2 个受影响场景，完成后清理临时 `dist/` |
| **模式 B：正式发版本出包** | 对外发布 `vX.Y.Z` 或 `vX.Y.ZrcN`；在独立 `release/vX.Y.x` worktree 冻结正式版号与 `mode = "release"` | 按下文五阶段流程执行 `--mode release --online` 多 Python 预检、基于同一份候选包跑 L6 并发真实验证、RC 演练、打标、先传 Release 再传 PyPI、发后复核与分支收尾 |

## 核心不变量

- **单一版本源**：版本只在 `corsi/__init__.py` 定义，`pyproject.toml` 通过 Hatch 动态读取，禁止在多处硬编码版本号。
- **双模式依赖配置**：`develop` 分支须保持 `.dev` 开发版本与 `mode = "develop"`；维护分支 `release/vX.Y.x` 须切为正式版本（或 `rc`）与 `mode = "release"`。`scripts/dependency_mode.py --check` 双向校验版本号与 `declared_mode`（防止 `.dev` 进入发版，也防止正式版号误合入 `develop`），同时校验直连 URL 依赖与容器资产映射。
- **零内置案例与容器模板解耦**：Wheel 只打包 `corsi/` 核心代码与 `corsi/application/catalog/catalog.yaml` 清单，禁止包含任何 `Dockerfile` 或运行时容器根资产（`CONTAINER_NO_FRAMEWORK_BASE`）；可选隔离镜像模板位于仓库根目录 `containers/liteagent.Dockerfile`（仅进入 sdist，按需由 `docker`/`podman`/`nerdctl` 构建）；全部已注册官方案例（动态读取 `catalog.yaml`）通过 `corsi example fetch` 经 Git 稀疏检出（或本地 `--source`）按需拉取，不再随 Release 上传案例压缩包。
- **先真实验证、再上传发布**：必须基于同一份待上传候选产物在干净环境中完成 L1–L6 真实产物验证（含无缓存在线装包与最小 E2E）后，才允许打标并上传；发布时先推送分支与 Tag，再向 PyPI 上传 Wheel/sdist，并同步发布 GitCode/GitHub Release（仅附项目自身产物与 Changelog）。

## 正式发版五阶段总览（模式 B）

1. **发版前准入**：在 `develop` 清零打包阻塞项，确认 `uv.lock` 与 `pyproject.toml` 一致、工作区干净，并清理旧 `dist/` 构建残留。
2. **版本分支与冻结**：基于最新 `upstream/develop` 创建 `release/vX.Y.x` 维护分支（独立 worktree），更新版本号、`mode = "release"`、`CHANGELOG.md` 并完成 `audit_doc_drift.py` 柔性复核。
3. **打标前强制门禁与真实产物验证**：执行 `scripts/dependency_mode.py --check --mode release`、`scripts/agent_lint/check.py`、`scripts/verify_docs.py --check`、单元与回放测试，随后运行 `scripts/release_preflight.py --mode release --online --python-versions 3.11,3.12,3.13 --dist-dir dist`（内置 catalog 完整性与本地 Git 仓稀疏检出验收）与 L6 真实验证。
4. **RC 演练与正式发布**：优先通过 `vX.Y.Zrc1` 在 TestPyPI 与预发布 Release 演练；确认无误后打 annotated tag `vX.Y.Z`，按“推送分支/标签 -> 创建 Release -> 上传 PyPI”顺序执行。
5. **发后轻量在线复核与收尾**：直连 PyPI 与默认 GitCode Release URL 抽检线上可用性；完成后将 `release/vX.Y.x` 合入 `main`，必要修复通过 `cherry-pick` 回合 `develop`（避免带回正式版本号或 `mode = "release"`），并将 `develop` 推进至下一 minor `.dev0`（如 `0.2.0.dev0`）。后续补丁修复先合 `develop`，再 `cherry-pick` 到 `release/vX.Y.x` 递增补丁号发布。

## 关键工具与测试入口

| 阶段 | 工具或测试入口 |
| --- | --- |
| 版本与双模式依赖审计（含 `declared_mode`） | `scripts/dependency_mode.py` |
| 官方案例清单完整性检查 | `scripts/release_preflight.py --check-catalog` |
| 快检打包审计与隔离冒烟（默认离线） | `scripts/release_preflight.py` |
| 发版前并行真实产物验证（在线 + 多版本 + strict twine） | `scripts/release_preflight.py --mode release --online --python-versions 3.11,3.12,3.13 --dist-dir dist` |
| 版本与依赖模式同步助手（校验 PEP 440，不改 `uv.lock`） | `.agents/skills/corsi-release/scripts/set_version.py` |
| 阶段 2（L6）多场景并发真实冒烟（预探 + 执行） | `.agents/skills/corsi-release/scripts/real_smoke_helper.py` |
| 架构、引用与 Skill 规范检查 | `scripts/agent_lint/check.py` |
| 文档与 CLI 一致性检查 | `scripts/verify_docs.py` · `tests/unit_tests/docs/test_release_docs_consistency.py` |
| 发版离线验收与卡带校验 | `tests/unit_tests/release/test_v0_1_0_acceptance.py` · `scripts/verify_cassettes.py` |
| 安装后 Wheel 资源检查 | `tests/system_tests/packaging/test_swebench_wheel.py` |

## 阶段 2（L6）真实闭环交互执行流程

在阶段 1 `scripts/release_preflight.py` 通过后，执行多场景并发真实冒烟前必须按以下顺序交互确认：

1. 运行 `.agents/skills/corsi-release/scripts/real_smoke_helper.py probe --dist-dir dist` 探测候选 Wheel、案例源目录、模型凭据布尔状态、OS/架构、Node 与 OCI 环境（绝不输出明文 Key）。
2. 基于 `probe` 结果向用户提问确认：① 本次勾选的场景与类别（默认 `--scenarios by-category` 按 5 个内置能力类别 `agent` / `workspace` / `coevolution` / `game` / `runtime` 自适应各选首个可用代表，不可用类别显式标 `SKIPPED`；支持 `category:<name>`、`all` 或显式场景 ID，高风险或受改动影响类别按需多挑）；② 并发度 `--workers`、轮数/预设/预算覆写及是否挂载 `--custom-recipe`；③ 模型凭据来源（环境变量或 `--env-file`）。
3. 调用 `real_smoke_helper.py run` 严格消费阶段 1 产出的同一份候选 Wheel 执行并发冒烟（不重新打包），复核 `summary.json` / `receipt.md` 与全局密钥扫描、`corsi-lab` 非空态结果；未勾选场景在回执中明确记为 `SKIPPED`，禁止标为 `PASS`。

## 可移植与证据隔离原则

- **不假设特定远端或作者路径**：执行前先用 `git remote -v` 核实目标仓库 URL 与真实 remote 名（不假设一定名为 `upstream`），并区分官方仓、同步仓与个人 fork，不把同名分支视为同一源码。
- **源码 / 证据 / 产物三目录隔离**：构建日志、`preflight-manifest.json`、锁差异与 `summary.json`/`receipt.md` 优先保存在源码目录外的 `EVIDENCE_ROOT`（通过 `--evidence-dir` 与 `--output-dir` 传入）。构建或验证失败时禁止交付旧目录中的同名产物。
- **三层授权边界**：① 仅要求分析/检视/改 Skill 时保持只读，不触发依赖安装或构建；② 用户要求本地出包与验证仅授权本地准备与验证，不等于授权提交、打标、推送或上传；③ 推送分支/标签、创建 Release 或上传 TestPyPI/PyPI 属不可逆外部写操作，必须另行获得用户明确授权。

## Agent 执行边界

- 推送分支/标签、创建或修改 GitCode/GitHub Release、上传 TestPyPI/PyPI 均属不可逆外部写操作；未经用户明确授权不得执行，也不得覆盖或绕过门禁失败。
- 在线无缓存装包、真实 Docker 构建、跨架构、真实 LLM 抽样与 `tests/system_tests/packaging/test_swebench_wheel.py` 若受当前环境限制未实际运行，必须在验收回执中明确标记为“未验证”并说明原因，禁止臆测通过。
- PyPI 禁止覆盖已发布版本；若已发布版本存在严重缺陷，只能 yank 问题版本并走补丁版本 `vX.Y.(Z+1)`。
