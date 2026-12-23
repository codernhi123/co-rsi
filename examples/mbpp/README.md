# MBPP 单 Skill 进化

[English](README.en.md)

**默认冒烟验证**　配方按种子 42 抽取 Train 8 题、Val 4 题、Test 4 题，只尝试进化一次，仅允许修改 `skills/main/SKILL.md`，用于检查流程能否跑通。Test 每题占 25 个百分点，不能据此判断能力提升。以下命令只准备数据，不执行进化或评分。

```sh
python -m corsi prepare --config builtin:mbpp/liteagent.yaml --output runs/mbpp-prepare
```

**正式实验（全量）**　确认预算后运行 `python -m corsi run --config builtin:mbpp/liteagent-full.yaml --output runs/mbpp-full --audit-final`。MBPP 使用 371/90/500 题，最多尝试 47 次。阶段和评测超时按题量自动计算。

仅用 Train 反馈修改 Skill，在相同 Val 题目上配对比较候选与父版本。冻结 Test，选版结束后再做最终评测。不要根据冒烟 Test 结果调参。确认 `final_complete` 为真后再报告 Test 成绩。报告随机种子、重复次数和有效评测覆盖率。

## 划分与判分

使用 [Google 原版 MBPP](https://github.com/google-research/google-research/tree/70cd6b999d08b56034854e5db1a6fbc1b4853c05/mbpp)。跳过示例题 1–10，保留 Test 11–510（500 题）、Val 511–600（90 题），从 Train 601–974 去掉与 Test 题面重复的 602、704、872（余 371 题）。

本协议公开题面和函数签名，隐藏参考实现及测试。每次提交完整 Python 源码，三条原始 test_list 全过得 1 分，不使用 challenge_test_list。此设置与公开测试用例的实验不可直接比较。

准备数据前先启动本地 Docker，按平台预置以下 Python 3.12 镜像。v2 将镜像 ID 和判分脚本摘要写入运行条件，旧版运行需重新 prepare，环境变化时拒绝续跑。不会自动拉取或在宿主执行。每题使用无网络、限资源的独立容器，无法确认清理时停止且不自动重试。树题提供 Node 接口。子进程将常见容器子类递归转为内建类型，监督进程仅接收 Python 字面量（合计最多 1 MiB）并独立比较。仅用于受控评测。

- ARM64 `python@sha256:d85015f061f0c189e6cc615135bf107d344b9eedcfaaf9d13c45aca0377c6a35`
- AMD64 `python@sha256:4a68d3169325c47e1bafbb86425220f03fbdff6f079a419e8d39407183288217`
