---
title: 狼人杀场景设计
author: guoyork
author_email: yongkang_guo@pku.edu.cn
type: D
id: D-20261123-werewolf-arena
modules:
- werewolf-arena
files:
- corsi/adapters/benchmark/games/werewolf/context/game/game.py
- corsi/adapters/benchmark/games/werewolf/context/game/players.py
- corsi/adapters/benchmark/games/werewolf/context/game/harness.py
- examples/werewolf_arena/src/optimize.py
sources:
- id: S_23_werewolf-arena
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 4bd020c78ec14791e8cad23a3f8b1453d0ec9554
- id: D-20261123-1607-werewolf-harness
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: c77dd86d6674b310c83c76df60c06a956f56d4e5
- id: F_20261123_1655_werewolf-harness-arena
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 8d912277a92d1a5e8f7008a44c8fe5434e504bc0
- id: F_20261125_0943_werewolf-six-player-sessions
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 29522dceb7ebd35d913abb7e4d029c9be78a0ba6
- id: B_20261123_1936_werewolf-reasoning-output-budget
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 3a032e8f07b6b4e2f22620353c093085f970173e
- id: B_20261125_1124_werewolf-native-startup-readiness
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 3f84137fd5587a013c8d9931326c581bc3cf5da0
---

# 狼人杀场景设计

狼人杀场景持有游戏状态和评分规则，Harness 玩家通过独立会话提交受校验动作，群体编排负责候选角色的组合与晋升。

## 职责与代码

游戏状态、玩家会话与多角色候选评估。跨模块接口沿所属 Spec 维护。

```text
corsi/adapters/benchmark/games/werewolf/
├── benchmark.py   # 固定任务和正式、开发评分
└── context/       # 优化目标与 Worker 设置，正式资源由游戏库维护
corsi/adapters/target/games/werewolf.py  # 运行快照中的单局
examples/werewolf_arena/                    # 初始 Harness、配方与独立场景入口
```

正式配方把案例提供的初始 Harness 与只读游戏材料捕获到同一快照。独立场景负责多局调度和配对报告。受管 Target 执行所选快照中的一局，并用快照里的模板发布回放。

## 机制与交接

```mermaid
flowchart TD
游戏状态 --> 玩家可见观察
玩家可见观察 --> 独立会话
独立会话 --> 动作校验
动作校验 --> 游戏推进
游戏推进 --> 对局评分
```

当前契约是六席三框架场景，早期八席方案不作为当前玩法。玩家仅接收自身可见信息，连续会话按玩家隔离；增量观察保留已交付游标，避免重复注入完整历史。方法可以改变角色资源，不能改变评估器的游戏规则或私有身份。

## 行为契约与经验

- [六席三框架狼人杀 Harness 场景规约](../../specs/S-35-werewolf-arena.md)

## 来源与署名

以下为迁移前的文档标识与原署名。源文件正文可在 Git 基线 `4eff5b388bec85faad22ac7a0c592ba98893db25` 追溯；也可用 `git show <sources.git_blob>` 读取对应原文；本页描述当前机制，历史验收不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `S_23_werewolf-arena` | guoyork | yongkang_guo@pku.edu.cn |
| `D-20261123-1607-werewolf-harness` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261123_1655_werewolf-harness-arena` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261125_0943_werewolf-six-player-sessions` | guoyork | yongkang_guo@pku.edu.cn |
| `B_20261123_1936_werewolf-reasoning-output-budget` | guoyork | yongkang_guo@pku.edu.cn |
| `B_20261125_1124_werewolf-native-startup-readiness` | guoyork | yongkang_guo@pku.edu.cn |

游戏执行与回放迁移见[S-36](../../specs/S-36-games.md)和[迁移记录](../../notes/N-20261203-games-migration.md)。

2026-12-07 的按用途归档保留策略见 [S-36](../../specs/S-36-games.md)，动机、实现取舍与验证范围见[游戏归档精简记录](../../notes/N-20261207-game-storage.md)。
