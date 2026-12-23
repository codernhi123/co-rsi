---
title: 运行入口设计
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: D
id: D-20261105-run-entry
modules:
- run-entry
files:
- corsi/cli/main.py
- corsi/application/command.py
- corsi/application/experiment_run.py
- corsi/kernel/state/run.py
sources:
- id: S_12_unified-cli
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: e0549e19ed5191d3a342912ef18e43fdca07f15e
- id: D-20261105-1721-unified-cli
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 4cefd9a91ffd6a8ddcd0169e536297365434031f
- id: D-20261116-1950-run-record-migration
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 390dafe22a83a6d0805112b41882e3544cd6c220
- id: F_20261116_1431_evolution-orchestrator
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 86842a814d09d19c885995384dc656e2bae59576
- id: F_20261116_2144_orchestrator-test-efficiency
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 85fe56c58fdaa1fddc03b612fdfe940b0afe101b
- id: F_20261201_1709_split-test-ownership
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 49758a0a56c49d7867c3ce321f964150c97579f8
- id: F_20261125_1031_shared-rollouts-incremental-context
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: b8f20227181853727613adbd88ba885b78f865ba
- id: F_20261110_1655_corsi-multi-resource-evolution
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 465a8d4a22d89d817e2acbf2b292f4a69226e8f8
- id: F_20261127_1053_skill-governance-and-unit-ci
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: ce1a38d11c45754352bb118a685e85af8f483cd7
- id: F_20261105_1710_test-layout
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 96610761ce6f0d04ca82d8f7f73e713ccf8b2624
- id: F_20261120_1107_substrate-broker-and-process-ownership
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 2076dd74aea03f8d71b413f42d21ac8a5b2c8d06
- id: F_20261125_1621_official_examples_consolidation
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: bb5a59805ce04ebc042a25df23a094de2ca00e37
- id: F_20261119_2112_retire-algotune-example
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 3310672d000a584f7decaeee82fea9c1d7569d09
- id: F_20261119_1618_first-open-source-release-layout
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 3d2db429d6ed877c9a9ace56a51fe14f1c7100ee
- id: F_20261109_1928_server-handoff
  author: gxh_1995
  author_email: aldPqlD8pFlEMl6X.gxh_1995@noreply.gitcode.com
  git_blob: 4e40b6433e5a282435d717feb89368aab97076e7
- id: F_20261119_1959_release-closure
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 34a0adf05eef734eb77e18983c86083a35314627
- id: F_20261117_2201_terminology-migration
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: a5627668597b47405d1dfd6e71605c1d5cebe11f
- id: F_20261125_1634_workswarm-resume
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 9c1bb0b4f1181d7f1ba9f41cb7e5136006db5e32
- id: F_20261118_1718_open-source-layout
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: ad8453f6acc186fdb76a4464a3097cd873f3aeb6
- id: F_20261119_1648_open-source-review-followup
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 5bbc06a41d38aa3cbb4193b5717d89fb57061642
- id: F_20261119_1733_adapter-roles-and-release-root
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: f3c7b06206bf56eab337aebeb796d782348e90df
- id: F_20261105_1744_unified-cli
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 852dcb8151f735c7cfa3a692708bc0803bd443ae
- id: F_20261119_1639_neutral-runtime-names
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: d64af19ac944538382be917f8427831adcaabc55
- id: F_20261119_1028_release-run-layout
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: cc1b0c864762a5e8c6c94002c826b858e35f7e1d
- id: F_20261118_0913_stable-document-indexes
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 9be6fc88ca70c80fe3895536aa1c58520894b894
- id: B_20261120_1447_develop-merge-layout
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 82b2ddd8c3a5c23f35f4172e7f057d0eaf5f2d63
- id: B_20261118_1002_remote-experiment-integration
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: a82178931ae6889a905d1812103cd16d7520b49c
- id: B_20261125_0942_develop-integration
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: fcde4c402a12de6b3413515107e1ac72f5bcc410
- id: B_20261120_1632_container-acceptance-fixture-budget
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 75b0b89802889817348539c78da0f4c67a2739bd
- id: B_20261120_0932_legacy-target-pair-check
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 9c3f5398ea220ad3d9036a17cbdbd6cf5675224c
- id: B_20261123_1515_local-batch-recovery
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: ce5a535bf439d88791f3fc2c4a26335013a232a2
---


# 运行入口设计

CLI 将用户命令交给公共准备、执行和报告入口；恢复先核对运行格式与冻结身份，再在同一运行锁内继续。

## 职责与代码

CLI、运行准备、格式识别和恢复入口。跨模块接口沿所属 Spec 维护。

```text
./
└── corsi/
    ├── cli/main.py  # 公开命令
    ├── application/
    │   ├── command.py  # 入口调度
    │   └── experiment_run.py  # Experiment 执行
    └── kernel/state/
        └── run.py  # 格式、锁和恢复交接
```

[main.py](../../../../corsi/cli/main.py) · [command.py](../../../../corsi/application/command.py) · [experiment_run.py](../../../../corsi/application/experiment_run.py) · [run.py](../../../../corsi/kernel/state/run.py)

## 机制与交接

```mermaid
flowchart TD
用户命令 --> 配置与预检
配置与预检 --> 运行锁
运行锁 --> 身份核验
身份核验 --> 执行或恢复
执行或恢复 --> 报告发布
```

新运行要求空目录。恢复读取已有 Recipe 身份；身份尚未发布的准备中断，可由调用方提供原 Recipe 继续。格式标记与框架发行版本分开，拒绝不支持的记录结构，不在打开运行时静默改写旧归档。最终报告成功发布后才显示完成，报告失败仍作为入口失败。

## 行为契约与经验

- [统一命令行规约](../../specs/S-12-unified-cli.md)
- [运行记录格式与恢复入口](../../specs/S-22-run-record-migration.md)

## 来源与署名

以下为迁移前的文档标识与原署名。源文件正文可在 Git 基线 `4eff5b388bec85faad22ac7a0c592ba98893db25` 追溯；也可用 `git show <sources.git_blob>` 读取对应原文；本页描述当前机制，历史验收不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `S_12_unified-cli` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `D-20261105-1721-unified-cli` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `D-20261116-1950-run-record-migration` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261116_1431_evolution-orchestrator` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261116_2144_orchestrator-test-efficiency` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261201_1709_split-test-ownership` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261125_1031_shared-rollouts-incremental-context` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261110_1655_corsi-multi-resource-evolution` | longyongliu | longyongliu@huawei.com |
| `F_20261127_1053_skill-governance-and-unit-ci` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261105_1710_test-layout` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261120_1107_substrate-broker-and-process-ownership` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261125_1621_official_examples_consolidation` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261119_2112_retire-algotune-example` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261119_1618_first-open-source-release-layout` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261109_1928_server-handoff` | gxh_1995 | aldPqlD8pFlEMl6X.gxh_1995@noreply.gitcode.com |
| `F_20261119_1959_release-closure` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261117_2201_terminology-migration` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261125_1634_workswarm-resume` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261118_1718_open-source-layout` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261119_1648_open-source-review-followup` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261119_1733_adapter-roles-and-release-root` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261105_1744_unified-cli` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261119_1639_neutral-runtime-names` | longyongliu | longyongliu@huawei.com |
| `F_20261119_1028_release-run-layout` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261118_0913_stable-document-indexes` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `B_20261120_1447_develop-merge-layout` | longyongliu | longyongliu@huawei.com |
| `B_20261118_1002_remote-experiment-integration` | longyongliu | longyongliu@huawei.com |
| `B_20261125_0942_develop-integration` | longyongliu | longyongliu@huawei.com |
| `B_20261120_1632_container-acceptance-fixture-budget` | longyongliu | longyongliu@huawei.com |
| `B_20261120_0932_legacy-target-pair-check` | longyongliu | longyongliu@huawei.com |
| `B_20261123_1515_local-batch-recovery` | longyongliu | longyongliu@huawei.com |
