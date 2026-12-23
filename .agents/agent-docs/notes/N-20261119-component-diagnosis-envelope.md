---
title: 原生响应信封与正文语义的适配边界
author: longyongliu
author_email: longyongliu@huawei.com
type: N
id: N-20261119-component-diagnosis-envelope
modules:
- operator-library
- harness-integration
files: []
status: frozen
sources:
- id: B_20261119_1004_component-diagnosis-envelope
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 27227830b3743dacc7bfdce4866186299e97d92b
- id: B_20261117_1747_jiuwenswarm-output-envelope
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 277148965e56786d1cfe329db05ad94ed3c5e98c
- id: B_20261112_1554_rrsi-structured-diagnosis
  author: yumotu
  author_email: 924602224@qq.com
  git_blob: 4981ae3d665b3f5397c2b1c98d9be8b9b873f581
---

# 原生响应的信封、正文与语义不能混为一层

历史组件诊断收到的响应有三种表面相似的失败：正文是合法 JSON 但包在完整代码块中；JSON 可解析但把文件路径填进组件键；原生事件信封太大但真正答案很短。它们需要在不同边界处理，不能统一“修复 JSON”或增大输出预算。

| 故障 | 可以做的适配 | 仍须拒绝的情况 |
| --- | --- | --- |
| 完整 JSON 代码块包住合法正文 | 在指定桥接入口严格解包，并保存原始响应 | 前后杂文、重复键、断裂 JSON、错误 schema |
| `prompts/system.md` 被填进组件键 | 在请求中区分路径与合法组件键，继续原校验 | 不猜测它等于 `instruction`，不把错误内容自动改对 |
| Jiuwen 推理事件挤占最终答案上限 | 投影正式答案，完整事件另作受管产物 | 模型 `length`、原生 error 和未知用量仍是真实失败 |

历史 RRSI 桥还曾把原生 `output/error/agent_usage` 字典当作普通文本读取。识别外层响应、提取正文与验证任务语义是三个步骤；正文提取成功不代表调用成功。当前要求见 [算子契约](../specs/S-08-basic-operators.md)与 [Harness 契约](../specs/S-15-agent-components.md)。

历史 Component 回放中，完整代码块解包后通过原 schema，两份错误组件引用仍被拒绝；这只证明适配和拒绝边界，不证明新提示能降低真实模型失败率。Optimize 后续只在专用桥启用严格解包，保留 Scope、预算及原子写入检查，不扩展为所有方法的宽松解析。

核对顺序是原始停止原因与计量、正式正文、完整 schema、任务与路径身份、最终副作用。[Jiuwen 输出回归](../../../tests/unit_tests/harness/jiuwenswarm/test_jiuwenswarm_output.py)承接答案投影；旧失败调用不靠恢复替换答案。本次未重放历史模型调用。

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `B_20261119_1004_component-diagnosis-envelope` | longyongliu | longyongliu@huawei.com |
| `B_20261117_1747_jiuwenswarm-output-envelope` | longyongliu | longyongliu@huawei.com |
| `B_20261112_1554_rrsi-structured-diagnosis` | yumotu | 924602224@qq.com |
