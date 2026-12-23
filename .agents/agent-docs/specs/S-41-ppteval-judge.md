---
id: S-41-ppteval-judge
type: S
title: PPT-Eval原生评分接入规约
author: sun_yuqi
author_email: sunyuqi4@huawei.com
modules: [benchmark-integration, evaluation]
files:
- corsi/adapters/benchmark/ppteval/benchmark.py
- corsi/adapters/benchmark/ppteval/runner.py
- corsi/adapters/benchmark/ppteval/launcher.py
- examples/ppteval/evaluate_files.py
- examples/ppteval/fetch_source.py
- tests/system_tests/adapters/benchmark/test_ppteval.py
---

# PPT-Eval原生评分接入

通过已有Benchmark prepare/create/grade接入官方PPTVerifier，不改变Evaluator、Pairwise、Gate或版本提交语义。初始外部版本660dc96a74db087f43270a45ec488c442176a636，ai-rubric0.2.5。此接入不等于所有120任务已经验证。

## 输入与冻结

配置source/python/task_ids/renderer_image，split默认val；model为name/base_url_env/api_key_env。源码由SOURCE.json声明版本与逐文件摘要；任务registry、所选rubric、原始PPTX、依赖版本、模型端点、固定渲染镜像及适配源码一同冻结。Python路径保留虚拟环境入口，不解析其符号链接；子进程-I隔离父进程PYTHONPATH。凭证只经环境传递，不写入请求和报告。

dataset_kind=official时从官方registry声明的位置读取原始文件，不允许file_overrides；fixture仅用于替代文件调试，报告和任务输入显式标记，不作为官方成绩。原始文件可向Target开放，rubric代码为private；Target返回result_artifacts.pptx的真实归档文件。不得使用候选提交的图片替代可信渲染。

## 评分与失败

原始verifier、diff、rubric函数保持不变，跳过上游包顶层GUI/Agent导入。原始和候选PPTX均由固定Office容器渲染，生成全页图片ZIP供官方评估器读取；非视觉任务不渲染。评分使用官方default、非关键权重0.3；include_reason=False，报告仍保留节点分数与已有叶节点理由，不为父节点总结追加模型调用。

官方数值映射为official_score、official_success（恰为1）。原始节点结果、文件SHA、条件身份、模型用量与渲染证据归档。仅Train输出可用于改进的逐项结果；验证/测试不开放给改进端。任务晋升仍需已有Gate，非关键扣分策略不自动等于硬门禁。

模型回执在完成和异常边界均保存，缺usage保留未知；转换／传输／解析异常、截图不可用及明显错误叶节点形成AdapterError，不把它们冒充候选得0分。上游函数自行吞掉的其他语义错误不能保证全部自动识别，效果验收需独立对照。单次总预算由受管子进程控制；retry_safe=False，恢复沿用既有正式记录，不擅自重调模型。

## 验证范围

已有规则夹具、正式Recipe归档/resume、配置/计量回归。官方原始文件下载与真实视觉模型调用当前受阻，未完成原始case和视觉裁判效果验收。LibreOffice截图与PowerPoint Online规范化可能不同，结果须保留环境身份，不宣称官方榜单复现。
