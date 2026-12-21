# PR 分栏填写指南

新建 PR 草稿时，将[简中版](../../../../.gitcode/PULL_REQUEST_TEMPLATE.zh-CN.md)、[英文版](../../../../.gitcode/PULL_REQUEST_TEMPLATE.en.md)或[默认版](../../../../.gitcode/PULL_REQUEST_TEMPLATE.md)的原始 Markdown 生成正文，保留原栏目与清单。修订已有 PR 时保留作者内容。`pr preview` 和 `pr publish` 按 `--template` 校验原注释，默认使用简中版。

**标题**　`<type>(<scope>): <具体变化>`。scope 可省略。正文依次填入所选模板的栏目。

## What type of PR is this?

```text
/kind <所选模板列出的类型>
```

根据实际行为选类型。例如，修复缺陷的提交标题用 `fix`，此处用 `bug`。

## What does this PR do / why do we need it

```text
此前 <操作或行为> 导致 <具体问题>。本次 <改动>，使 <用户或调用方> 能够 <可观察的结果>。
```

涉及旧配置、已有归档或公共 API 时，补充对现有用户的影响和迁移办法。

## Which issue(s) this PR fixes

完整解决唯一关联的 Issue 时，填写一行 `Fixes`：

```text
Fixes #<编号>
```

仅关联或部分交付时单独写一行 `Refs #<编号>`，在变更说明中交代已完成和剩余范围。保持该 Issue 开放，发布后核对服务端唯一关联。

## 测试场景与结果

在简中版的 Test Plan and Test result 或英文版的 What scenarios were tested 栏填写。默认版将证据放入变更说明。

```text
在 <环境或输入条件> 下执行 <命令或操作>，观察到 <实际结果>。
```

一个场景用一行。多组验证可用“条件 / 操作 / 结果”表，分别记录替身与真实后端、通过与跳过。性能比较补上基线、样本和计量口径。重要场景尚未执行时写明原因。

涉及非豁免代码或 ST 改动且未完全被 PR CI 冒烟覆盖时，先运行 `scripts/select_st.py --run-local --base <base> --head <head>`（本地缺少真实环境跳过 `live_env` 时追加 `--skip-live-reason "<原因>"`；干净工作区下自动复用未改动 ST 包括 `live_env` 的 Git 内容指纹缓存，需强刷时追加 `--no-cache`）将 ST 报告表格附入「Associated ST Report」栏；`gitcode.py` 在 `preview` / `publish` 时会自动校验表格覆盖范围与提交 SHA 匹配。

## 自查

保留所选模板的复选框及原文。简中版和英文版按 Self-checklist 核对设计、测试、验证、接口和文档；默认版按 Code review checklist 核对。已有证据的完成项勾选，待评审、尚未验证或不适用的项保留空框并简注原因。
