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

## 冻结后评测 MBPP+

迁移到单一包后，CLI 入口为 `python -m corsi.adapters.benchmark.mbppplus`。开始新运行前，请同步更新旧脚本和 Recipe 的模块路径。

保留原版 Train/Val 选版流程。冻结 Skill 后，按 [EvalPlus v0.2.0](https://github.com/evalplus/mbppplus_release/releases/tag/v0.2.0) 的公开题面独立生成一次答案。
默认 `mbpp_test` 选与原版 Test 同号的 224 题，其中 3 题函数名不同，不能直接改写原版答案的 ID。两组测试使用同一份源码。
`--scope full` 启用全部 378 题，与本配方 Train/Val 分别重合 107/39 个 ID，仅适合独立报告。导出和评分须使用相同范围。

```sh
curl -fL https://github.com/evalplus/mbppplus_release/releases/download/v0.2.0/MbppPlus.jsonl.gz -o MbppPlus.jsonl.gz &&
gzip -dc MbppPlus.jsonl.gz > MbppPlus.jsonl &&
python -m corsi.adapters.benchmark.mbppplus --dataset MbppPlus.jsonl --export-prompts --output prompts.jsonl
```

只将 prompts.jsonl 交给生成端，保留官方题面中的公开示例。原始数据含私有测试和参考解，放在生成端无法访问的位置。
每题输出一行 JSON，字段为 `task_id`（如 `Mbpp/11`）和 `solution`（含导入的完整 Python 源码，无 Markdown 围栏）。
每题源码按 UTF-8 编码后最多 1 MiB。CLI 会在启动 Docker 和创建输出文件前检查全部答案，超限时报告行号并退出。每批评分固定使用同一份判分脚本，摘要写入 summary。

MBPP+ 和 HumanEval+ 共用标准输入（stdin）传递私有请求，CLI 仍从 `--solutions` 指定的文件读取答案。恢复旧实验前，请核对[判分脚本兼容性](../humanevalplus_judge/README.md#从旧版判分脚本升级)。
准备本地 Linux Docker 镜像，含 Python、GNU timeout 和 evalplus==0.3.1 及其依赖，允许 SETUID、SETGID 和清理跨 UID 超时进程所需的 KILL。容器将 OpenBLAS 和 OpenMP 线程数设为 1。仅使用校验过的可信数据集，参考代码以容器 UID 0 运行。作答进程通过 spawn 启动，降权至 UID/GID 65534 并通过身份、能力与 NoNewPrivs 检查后才运行作答。降权失败会中止判分。判分入口和共享降权模块共同纳入脚本摘要。EvalPlus 仍在作答进程内比较期望输出，仅用于受控模型输出。

```sh
python -m corsi.adapters.benchmark.mbppplus --dataset MbppPlus.jsonl --image corsi-evalplus:0.3.1 --solutions answers.jsonl --output scores.jsonl
```

每题记录源码摘要和测试计数。base_pass 是 EvalPlus 基础测试成绩，plus_pass 只看新增测试，correct 要求二者全过。
Mbpp/793 没有增强输入，沿用 EvalPlus 空套件行为。上述基础成绩与 Google 500 题成绩分开报告。
末行 summary 给出覆盖率和已评分题目的均值。缺题退出码为 2，不补零。环境错误中止且无 summary，已有文件不会被覆盖。
原生 Recipe 可按 module `corsi.adapters.benchmark.mbppplus.benchmark`、name `MBPPPlus` 引用，config 提供 dataset、image、scope。仅支持 Test。
