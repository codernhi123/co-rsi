# Aider Polyglot 单 Skill 实验

[论文题单、完整题库与自定义抽样](../task-lists.md)支持从原配方生成独立实验。下文说明原配方的默认行为。

[两轮 Experiment](jiuwenswarm-skill.yaml) 复用 JiuwenSwarm 通用的 `resources` 配置（`qa_skill_v1` 和 Broker Worker），通过 `target.components.skill: [skills/strict_output/SKILL.md]` 限定演进范围。每轮使用 10 道 Train，唯一可改路径为 `skills/strict_output/SKILL.md`。每题允许读取 Skill，最终只交一次 JSON 对象，键为题面列出的全部实现文件路径，值为完整源码。禁止额外文件和代码围栏。Target 上限为 3 次调用、16,384 输出 token、300 秒，Worker 为 32,768 输出 token、600 秒。评估重复和失败重试分别为 1 和 0，主指标为 `pass_at_1` 的均值。

## 数据

固定 [Aider 7e0611e](https://github.com/Aider-AI/polyglot-benchmark/tree/7e0611e77b54e2dea774cdc0aa00cf9f7ed6144f)，对照 [DGM a565fd2 的提取脚本](https://github.com/jennyzzt/dgm/blob/a565fd2d1dca504ef5104a7cc0f3bdc4ab9b4fd2/polyglot/prepare_polyglot_dataset.py)及 [small、medium](https://github.com/jennyzzt/dgm/tree/a565fd2d1dca504ef5104a7cc0f3bdc4ab9b4fd2/polyglot/subsets)。三份下载均校验 SHA-256。按 `语言__练习目录名` 取题，small 10 题原序作 Train，medium 50 题原序剔除唯一交集 `python__dominoes` 后 49 题作 Val，其余 166 题按 ID 升序作 Test。**CO-RSI 本地划分与 Red Queen 题数相同，ID 待核。** seed 42 用于轮内采样，固定成员不洗牌。

按去除语言前缀后的练习名比较，Train/Val、Train/Test、Val/Test 分别有 2、8、24 个重名。不可据此宣称所有题目概念都未见过。

Target 仅见题面、起始实现和必要的只读接口。测试与辅助文件由评分器按任务从私有工件取出。Rust 的 Cargo.toml 固定只读。缓存与运行输入含原始归档，请勿放入候选或共享给模型。

## 离线验收

在仓库根目录使用已同步的环境。首次缺缓存时可单独运行下方注释行下载约 6 MiB 公开数据。离线测试无需密钥，默认跳过容器。请选新的输出目录。

```bash
export PYTHONPATH="$PWD/src:$PWD"
export CORSI_POLYGLOT_CACHE="$PWD/examples/polyglot/.audit.tmp/cache"
# .venv/bin/python -c 'import os; from corsi.adapters.benchmark.polyglot.data import sources; sources(os.environ["CORSI_POLYGLOT_CACHE"])'
.venv/bin/python -m pytest -q tests/{unit_tests,system_tests}/adapters/benchmark/polyglot
MODEL_NAME=offline WORKER_MODEL_NAME=offline .venv/bin/python -m corsi prepare \
  --config examples/polyglot/jiuwenswarm-skill.yaml --offline \
  --dataset-cache "$CORSI_POLYGLOT_CACHE" --output examples/polyglot/example.tmp
```

`prepare` 仅生成输入。正式演进前须用实际模型标识重新准备，配置 Broker 和 JiuwenSwarm 镜像，再执行 `.venv/bin/python -m corsi run --resume --output <正式实验目录> --offline`。`--offline` 仅限制数据下载，运行会请求模型。

## 评分环境

多语言评分器 `polyglot:docker-pass-at-1-v2` 在准备评分时解析本机镜像 ID，写入运行身份。在恢复和执行多语言用例前检查镜像是否变化，并用冻结的 ID 而非标签启动容器。缺镜像或身份变化按基础设施异常中止，不得补零。更换镜像后请新建运行目录。数据清单验证可独立于容器完成。

已有完整镜像和上文缓存时运行以下验收。每种语言各提交一份正确实现和一份错误实现，C++ 仅复用 Train 中的 Catch 框架文件。固定样例不需要模型调用。

```bash
CORSI_POLYGLOT_DOCKER=1 CORSI_POLYGLOT_MULTILINGUAL=1 \
  .venv/bin/python -m pytest -q -ra tests/system_tests/adapters/benchmark/polyglot
```

`polyglot:docker-pass-at-1-v3` 将 Python 测试完成信号与标准输出、错误输出分开。普通打印、缓冲刷新和退出时打印不参与判分。评分入口摘要已变更，旧实验需用原版本复查。

Python 34 题用 unittest 和已在本机的 Python 3.12 slim，按主机 arm64 或 amd64 选择 [固定镜像摘要](../../corsi/adapters/benchmark/polyglot/scoring.py)。可单独授权运行 `CORSI_POLYGLOT_DOCKER=1 .venv/bin/python -m pytest -q tests/system_tests/adapters/benchmark/polyglot -k python_docker` 验证正例、错答、语法错误、提前退出和超时。Docker CLI 只接受本机 Unix socket，macOS 也会检查 `~/.docker/run/docker.sock`。

其余 191 题需预置 `corsi-polyglot:1`，构建定义见 [Dockerfile](Dockerfile)，在获准构建的环境使用 `docker build -t corsi-polyglot:1 - < examples/polyglot/Dockerfile`。Go 39 题用 go test，C++ 26 题用 Catch，Java 47 题用 JUnit 5，JavaScript 49 题用 Jest，Rust 30 题用离线 Cargo。启用 C++ 全测、Java 与 JS 默认跳过的用例和 Rust ignored 测试。Go 的临时目录必须是可执行挂载下的独立子目录，避免 Go 忽略项目根目录的 go.mod。六语言正反例仅检查评分链路。与上游构建脚本、可选特性或 Aider 多次编辑得分的等价性仍待核实。

每题通过 stdin 送入独立、无网络、非 root、只读根目录的 Docker 容器，无项目挂载、无宿主凭据、禁止拉取和宿主回退。限制为 1 CPU、1 GiB、128 进程、256 KiB 提交、90 秒容器内测试，外层评分限时 120 秒。仅监督进程退出码传递判定，原始日志不公开。提交格式、编译、断言或单题运行超时失败计 0，镜像、传输、私有工件或清理异常中止评分。测试和提交在同一语言运行时交互，不能保证抵御任意恶意篡改测试框架。
