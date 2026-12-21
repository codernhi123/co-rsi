# 使用自备问答数据（JSONL）评测与演进

本指南说明如何在配置中接入本地 `musique`、`hotpotqa`、`nq`、`triviaqa` 或 `searchqa` JSONL 数据集，并核验生成的数据清单与评分协议。

## 适用场景与非目标

- 适用：已有本地 JSONL 问答文件，希望执行基线评测、冻结迁移评测或三分演进运行。
- 不适用：首次体验内置 SearchQA 流程请先阅读[第一次评测并演进一个 Agent](../../tutorial/01-first-evolution.md)。

## 前置条件

- 已完成源码或 wheel 安装，并准备好目标 Harness 所需的运行环境与模型凭据。
- 基线或冻结迁移只需 `test` 划分；普通演进需提供 `train`、`val`、`test` 三个划分（本地 OPRO 可省略 `val`）。

## 操作步骤

### 1. 准备符合字段规范的 JSONL 文件

每行一条记录，框架按文件行序登记任务。

| 名称 | 每行的字段 | 默认评分协议 |
| --- | --- | --- |
| `musique` | MuSiQue-Ans 的 `id`、`question`、`answerable: true`、`answer`、`answer_aliases`、`paragraphs`（含 `title`、`paragraph_text`） | `musique_answer_em_f1` |
| `hotpotqa` | `_id` 或 `id`、`question`、`answer`、`context`（`[标题, 句子列表]` 或同长 `title`/`sentences` 数组） | `hotpot_answer_em_f1` |
| `nq`、`triviaqa` | MRQA v2 记录的 `qid`、`question`、`answers` 及所属段落的 `context`（每行一题） | `text_em_f1` |
| `searchqa` | `id`、`input` 和 `answers`（保留 SkillOpt 题面中的指令、上下文与问题分隔） | `variant: skillopt-hard-f1` 或 `text-em-f1` |

MuSiQue 单行示例：

```json
{"id":"q-2","question":"Which city hosted the event?","answerable":true,"answer":"London","answer_aliases":["City of London"],"paragraphs":[{"title":"Event","paragraph_text":"The event took place in London."}]}
```

### 2. 在 YAML 中替换 `evaluation.benchmark`

相对路径以声明它的 YAML 文件所在目录为基准；框架按输入派生题量，若显式声明 `counts`，准备时会核对实际行数；训练采样默认 `seed: 0`。

```yaml
evaluation:
  benchmark:
    use: musique
    config:
      source: local
      splits:
        test: data/musique-test.jsonl
```

仅执行评测时，设置 `loop.max_attempts: 0` 与 `orchestrator: {use: evaluation, operators: {}}`，保留所选 Harness 与其他运行参数。

### 3. 运行评测

```sh
uv run corsi evaluate --config my-evaluation.yaml --output runs/my-evaluation
```

需要逐条发送题目时，将评估并发设为 `1`。

## 验证成功

执行后检查 `runs/my-evaluation/input/dataset/manifest.json`：

- 退出码为 `0`，且 `manifest.json` 记录了输入 SHA-256、切分成员顺序、评分协议和准备后的文件摘要。
- Target 仅接收公开题面；参考答案与别名保存在评分侧私有文件，请将运行目录按含私有答案的工件管理。

## 常见问题排查

| 现象 | 原因 | 处理方式 |
| --- | --- | --- |
| 准备阶段报题量不匹配 | 显式声明的 `counts` 与 JSONL 实际行数不一致 | 修正 `counts` 或直接省略由框架自动派生 |
| 恢复时提示适配器实现摘要不一致 | 当前 Co-RSI 版本或原始输入与创建运行时不同 | 使用创建该运行时的 Co-RSI 版本与原始输入恢复 |
| 字段校验失败 | JSONL 行缺少必需字段（如 `answerable: true`） | 对照上表补齐字段并确认每行仅包含一题 |

## 相关参考

- [实验配置参考](../../reference/experiment-config.md)
- [评估、版本比较与结果解释](../../explanation/evaluation-and-comparison.md)
