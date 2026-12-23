---
id: N-20261207-game-storage
title: 游戏实验按用途精简归档
type: N
author: guoyork
author_email: yongkang_guo@pku.edu.cn
modules:
- werewolf-arena
- rsi-lab
- operator-library
- run-entry
files:
- corsi/adapters/target/games/game.py
- corsi/adapters/target/games/practice.py
- corsi/adapters/target/games/client.py
- corsi/orchestration/operator/optimize/private_artifact.py
- corsi/adapters/target/games/tetris.py
- corsi/adapters/target/games/tank.py
- corsi/adapters/target/games/kitchen.py
- corsi/adapters/target/games/werewolf.py
- examples/werewolf_arena/src/optimize.py
- examples/tank_arena/cli.py
- corsi/adapters/benchmark/games/tank/context/match.py
- corsi/adapters/benchmark/games/kitchen/context/match.py
- corsi/adapters/benchmark/games/werewolf/context/tools/match.py
- corsi/adapters/benchmark/games/werewolf/context/game/arena.py
- corsi/adapters/benchmark/games/tetris/context/tools/tetris_arena/arena.mjs
- plugins/rsi-lab/tools/rsi_lab_game.py
- plugins/rsi-lab/tools/rsi_lab_core.py
- tests/system_tests/examples/games/test_game_storage.py
- tests/system_tests/examples/games/test_game_interface.py
- tests/unit_tests/examples/tank_arena/test_tank_private.py
- tests/unit_tests/examples/werewolf_arena/test_werewolf_arena.py
---

# 游戏归档精简与远程整合

2026-12-07，在 85aec86 的独立分支 codex/game-storage 实施。用户明确确认四项优化：取消重复回放、压缩可保留数据、按用途记录以及限制历史复制。当前契约见 [S-36](../specs/S-36-games.md)。

## 实际行为与取舍

Validation/Test 只存结果及必要身份、生命周期、计量；训练和独立展示保留单份压缩回放。manifest 升为 schema 2，插件与容器摘要同步兼容新旧格式，坦克独立 render 和狼人杀训练历史复用也读取 gzip。展示保留帧而不记录学习轨迹。俄罗斯方块完成后移除本次复制的运行脚本，它们仍属于原快照。

不主动修改任何已有实验数据，也不删除权重、训练完成报告、正式 Journal 或候选快照。监督端保留全量本人历史，每轮只投影最近 3 次完整尝试及 3 次练习，其他尝试留状态摘要。这样避免全历史逐轮复制，但仍有有界副本；远期需要任意旧材料时应另设计受控按需读取。

Windows 真实测试发现原最小环境白名单遗漏大写 SYSTEMROOT，导致 Node CSPRNG 初始化失败。将白名单按大小写无关匹配，仍不暴露模型凭据；这是本次验证所需的启动修复。

## 验证与范围

Windows Python 3.13、Node 24.19，任务本地 pytest/PyYAML/httpx，PYTHONPATH 指向独立源码。禁用自动插件与缓存，测试数据位于主仓 local_runs/game-storage-*。没有运行格式化或静态检查工具，也没有付费模型调用或全量回归。

- tests/system_tests/examples/games/test_game_storage.py：9 项通过，30.83 秒；四游戏各执行 val/test/train/showcase 共 16 局真实子进程。断言结果模式无回放/训练文件、训练/展示单份 gzip、插件 JSON 往返、摘要传输、损坏摘要拒绝、有界本人历史和传输清理。
- 四游戏对比中坦克、俄罗斯方块和狼人杀 preview 比较正式评分输出；厨房使用 10 拍片段比较 standings，并确认正式评分器仍拒绝片段。不能据此声称完成厨房 6300 拍全局回归。
- 直接兼容回归 8 项通过，14.84 秒：三游戏私有练习与发布、狼人杀 preview 发布、新旧读取、真实 Validation 评分、失败尝试日志归档。包含一个与新增套件重复的狼人杀用例。
- 狼人杀训练历史复用：1 项通过，0.72 秒，包含旧 JSON 与新 gzip、错误终局及 preview 拒绝；只使用确定性历史数据，未调用真实后端。
- node --test --test-name-pattern=game tests/plugins/rsi_lab/rsi_lab_frontend.cjs：3 项通过。

Linux root/UID/Landlock 练习服务与真实狼人杀三后端本轮未执行，Docker 当时未启动。当前证据不替代这些环境验收。旧归档读取已覆盖，未执行已有用户运行的恢复或清理。

补充验证：新增坦克独立 CLI 对 JSON/gzip 渲染的真实子进程往返断言，复用压缩回放完整性与摘要传输用例，1 项通过（2.96 秒）。按 corsi-review 沿模式决策、引擎写入、发布、摘要传输、插件及训练复用完成只读复查，已修正发现的练习变量与直接消费者兼容问题。

## 同步远程后的实施修订（2026-12-07）

原本地实现提交为 4e6d196；发布整合以 upstream/develop 的 ce3840c 为基线，分支 codex/game-storage-sync。正式 Target 与 Benchmark 已分离，规则资源迁入 corsi/adapters/benchmark/games，归档策略迁入 execute_snapshot/publish_replay。保留 CORSI_EXECUTION_SCOPES 环境、私有练习锁、请求单次消费、截止时间和清理不确定性传播；不恢复旧 GameTarget 或旧 examples 适配器路径。

前述旧基线测试结果仅作为历史记录。整合后的厨房正式 Target 拒绝练习片段，因此新验证改用完整 6300 拍对局；新 Benchmark 消费 payload 并返回 scores。最终验证结果随同一记录补充，不能将旧基线通过结果当作新基线证据。


本记录承接原 F_20261207_1030_game-storage（guoyork，yongkang_guo@pku.edu.cn），原文保留在本地提交 4e6d196 和原分支。按同步后的仓库 D/S/N 规范以 Note 交付，不将旧实现路径或旧基线证据覆盖到新接口。

## 最新整合验证

- 新的 test_game_storage 系统用例覆盖坦克、Tetris、狼人杀 preview 各 val/test/train/showcase（12 局），以及厨房 3 种捕获模式的真实 10 拍练习。厨房独立断言正式 Target 和 Benchmark 都拒绝片段；本证据不代表厨房完整局的模式评分等价。
- 厨房此前完整 6300 拍对照确实执行，但策略/VM 时限 fault 使分数不稳定，故归档模式验证改在实际拥有记录行为的 Game 边界进行，保留完整局限制。没有修改规则或扩张策略时限。
- 直接契约 UT：8 passed（1.79 秒）；三种私有练习与正式 Tank/Tetris 冻结资源消费者 ST：5 passed（77.65 秒）；前端游戏测试：3 passed；新的厨房记录/片段拒绝用例：1 passed（8.35 秒）。完整新系统用例最终结果另附。
- Linux UID/Landlock 与狼人杀真实后端、本地用户已有运行的恢复仍未执行；没有全量回归或付费模型调用。

最终整合结果：test_game_storage 全部 9 项通过（33.21 秒）。其中三游戏 12 次正式 Target 调用，厨房为 3 次真实短练习及正式片段拒绝；结果与证据边界如上，不复用旧基线结论。

补充澄清：完整厨房局确认出现策略 fault，但没有逐席取得具体错误原因；前文“VM 时限导致”的归因是尚未证实的推测，不作为最终结论。VM 在此指 Node.js 策略沙箱，正式限制未调整。PR 验证说明已同步采用此准确口径。

PR !21 的 CodeCheck 只报告 private_artifact.py 提示词一行 189 字符超过 120；手动拆为相邻字符串，内容及行为不变。逐文件文档校验已通过 3 项：本机 Git 对 CRLF 空行误判忽略，临时统一 .gitignore 换行后校验并按原字节恢复，没有修改任何忽略规则。

评审修复：历史摘要对每份 delivery-status.json / failure.json 捕获读取或 JSON 错误，并拒绝非对象 JSON；损坏状态标记 unreadable，保留原文件，其他尝试与下一轮 Worker 不受阻断。新增空文件、截断对象、数组和 null 四种离线回归。首次 UT 被新提交触发的 Jenkins 中止（exit 143），不能记为测试断言失败。

CI 完整执行结果：3170 passed、9 failed、8 skipped。1 项失败是狼人杀 faction 测试的 play 替身未提供新增的 seed/products/lineup/player_calls 终局身份，已按真实 play 协议补齐；其余 8 项均为 CI Python 镜像缺少 Node.js 导致真实游戏 ST 无法启动。按现有 Tank ST 约定，仅依赖 Node.js 的系统用例在缺失运行时时显式 skipped，纯 Python UT 和狼人杀 preview 继续执行。本地 Node.js 环境中的真实系统断言保持不变。

CI 修复定向复测：本地 Node 24.19 下相同最小集 15 passed（106.87 秒）；仅在测试进程中模拟 node 不可发现时 7 passed、8 skipped（13.63 秒）。后者只验证缺少运行时的选测行为，不作为真实游戏通过证据。未执行本地全量回归。
