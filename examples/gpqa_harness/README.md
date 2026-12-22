# GPQA 单 Skill 进化

[English](README.en.md)

**默认冒烟验证**　配方按种子 42 抽取 Train 8 题、Val 4 题、Test 4 题，只尝试进化一次，仅允许修改 `skills/main/SKILL.md`，用于检查流程能否跑通。Test 每题占 25 个百分点，不能据此判断能力提升。以下命令只准备数据，不执行进化或评分。

```sh
python -m corsi prepare --config builtin:gpqa/liteagent.yaml --output runs/gpqa-prepare
```

首次准备下载 [Irving David Rein 等人发布的 GPQA](https://github.com/idavidrein/gpqa/tree/56686c06f5e19865c153de0fdb11be3890014df7) 原始压缩包，按 SHA-256 校验。已有缓存时可加 `--offline`。原数据采用 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) 许可。请勿公开缓存、题目、私有答案或包含原题的轨迹。

**正式实验（全量）**　确认预算后运行 `python -m corsi run --config builtin:gpqa/liteagent-full.yaml --output runs/gpqa-full --audit-final`。GPQA 使用 199/50/198 题，最多尝试 25 次。阶段和评测超时按题量自动计算。

仅用 Train 反馈修改 Skill，在相同 Val 题目上配对比较候选与父版本。冻结 Test，选版结束后再做最终评测。不要根据冒烟 Test 结果调参。确认 `final_complete` 为真后再报告 Test 成绩。报告随机种子、重复次数和有效评测覆盖率。

## 划分与判分

- Main 448 题中，依 Record ID 和题面、选项核对 Diamond 198 题，全部保留为 Test 候选。剩余 250 题中，排除正确答案与干扰项去除首尾空白后完全相同的 1 题。保留仅干扰项之间重复的题，保留科学符号的大小写。
- 其余 249 题按固定 ID 哈希排序，前 199 题为 Train，后 50 题为 Val。改变 seed 只影响各池内抽样和选项顺序。此划分为 CO-RSI 自定义协议。
- 四个选项按 seed、题目 ID 和选项文本的哈希排序。公开输入仅有题面、选项和作答格式。末行接受单个裸选项字母/括号字母或 `Final answer: B`（兼容常见 Markdown/LaTeX 包裹，如 `**Final answer: B**`、`\boxed{B}`），同时继续拒绝多选、正文误取与前后冲突声明；未完成调用及损坏的评分材料报错。
- 与其他结果对比时应注明题目范围、选项排序、输出协议和采样次数。
