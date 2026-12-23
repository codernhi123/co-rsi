---
title: 调用计量设计
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: D
id: D-20261105-metering
modules:
- metering
files:
- corsi/substrate/metering/llm_meter.py
- corsi/substrate/metering/pricing.py
- corsi/substrate/metering/external_agent_meter.py
- corsi/kernel/dispatch/worker_model.py
sources:
- id: S_06_call-metering
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 066a4c04e9222b14026c6d74f50ff10bf1687ed9
- id: D-20261105-1420-call-metering
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: a44f51d9d06134b23765aa34449f9918ca2584b9
- id: F_20261114_1737_usage-budgets
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 5a8a86ce7d1bfbcae5c2d86f952d10f9deb67e83
- id: F_20261105_2100_nested-model-pricing
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: d719646a142c917babba0fb9696d556b921c5d64
- id: F_20261105_2028_yaml-price-config
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 188baa9adbb802d0e9afbfdfb2afb6a6c553c7df
- id: B_20261113_1459_ace-unknown-usage-diagnostics
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 1704e867f6561fc9c0fb3cbe9878622c2a62a791
- id: B_20261116_1431_active-model-cost-policy
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: a72c703e9d4af1b9ae6f55833b85b898fd8d0bcd
- id: B_20261126_1054_native-agent-token-coverage
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 22cdfa48c1cbdc287ed26ad655e969e8d7fb8a45
---

# 调用计量设计

计量层按每次物理调用登记可核实用量，再用冻结价格计算费用；未知用量保留未知并触发相应预算保护。

## 职责与代码

物理调用用量、价格快照与预算保护。跨模块接口沿所属 Spec 维护。

```text
./
└── corsi/
    ├── substrate/metering/
    │   ├── llm_meter.py  # 调用登记与汇总
    │   ├── pricing.py  # 价格与费用
    │   └── external_agent_meter.py  # 外部 Agent 用量
    └── kernel/dispatch/
        └── worker_model.py  # Worker 模型调用
```

[llm_meter.py](../../../../corsi/substrate/metering/llm_meter.py) · [pricing.py](../../../../corsi/substrate/metering/pricing.py) · [external_agent_meter.py](../../../../corsi/substrate/metering/external_agent_meter.py) · [worker_model.py](../../../../corsi/kernel/dispatch/worker_model.py)

## 机制与交接

```mermaid
flowchart TD
物理调用 --> 用量事件
用量事件 --> 归档去重
归档去重 --> 预算检查
归档去重 --> 报告汇总
```

失败与重试分别计量，不能拿一次成功响应覆盖先前消耗。资源已清理不意味着审计已保存；恢复仍须按执行身份补取可用审计。零轮运行只检查实际启用组件的模型价格；原生会话旁路记录不能冒充正式全量账单。

## 行为契约与经验

- [调用用量与预算规约](../../specs/S-06-call-metering.md)


## 参与调用与用量完整性

价格覆盖按实际活跃组件计算，零尝试时未启用的 Worker 不应使有效成本上限失效。原生 Agent 多轮用量按归档绑定的 session 和 request_id 读取、去重；部分已知用量不能推定全实验完整。旧运行的旁路补充绑定 run_id 并与正式账单区分，见 [S-06](../../specs/S-06-call-metering.md) 与 [S-34](../../specs/S-34-result-reading.md)。

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `S_06_call-metering` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `D-20261105-1420-call-metering` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261114_1737_usage-budgets` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261105_2100_nested-model-pricing` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261105_2028_yaml-price-config` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `B_20261113_1459_ace-unknown-usage-diagnostics` | longyongliu | longyongliu@huawei.com |
| `B_20261116_1431_active-model-cost-policy` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `B_20261126_1054_native-agent-token-coverage` | guoyork | yongkang_guo@pku.edu.cn |
