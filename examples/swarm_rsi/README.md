# Swarm RSI 三角色团队（阶段 B 设计）

本目录是 **CO-RSI × JiuwenSwarm** 的最小群体智能设计包，评测仍走 SWE-bench 官方评分。  
**不改**官方评分：最终仍交 `git_patch`，由 `benchmark.use: swebench` 判定 `resolved`。  
单智能体对照配方留在 [`../swebench/`](../swebench/README.md)，本目录只放三角色配方。

## 命名（与官方 study 一致）

| 词 | 含义 |
| --- | --- |
| `baseline` | 冻结评测，不演进 |
| `component` | 组件演进（改 prompt / skill 等） |
| `session-team` | 同一会话内定死 Planner / Editor / Reviewer |
| `predefined-team` | 原生 `team.work.normal`，固定 `predefined_members` |
| `build-team` | 原生动态组队（`build_team`） |
| `smoke` | 小题量冒烟（真实跑，题少：2/1/1） |

没有上述团队词的配方是单智能体对照，使用官方文件：  
[`../swebench/jiuwenswarm-baseline-smoke.yaml`](../swebench/jiuwenswarm-baseline-smoke.yaml)、  
[`../swebench/jiuwenswarm-component-smoke.yaml`](../swebench/jiuwenswarm-component-smoke.yaml)

本目录 `session-team-*` 的 Target / broker `max_turns`、`max_calls` 为 **36**；`predefined-team-*` 冒烟先用 **72 / 900s**。单智能体官方 smoke 仍为 **24**。冒烟以跑通为主，不要求同预算消融。

## 现状边界

| 层级 | 能力 |
| --- | --- |
| 产品 AgentTeams | 支持 `predefined_members` / `build_team` 动态组队 |
| CO-RSI Jiuwen Target | `session-team` 仍走单 Agent `--run-json`；`predefined-team` 由候选根目录冻结的 `team.yaml` 启动原生 `team.work.normal` |

阶段 **B1** 用同一会话内定死三角色流水线；**B2** 使用固定 `predefined_members`；**B3** 才进入 `build_team`。

## 固定角色

| 角色 | 职责 | 工具 |
| --- | --- | --- |
| Planner | 读 issue 与相关源码，产出改动计划 | `list_files`, `read_file` |
| Editor | 按计划做最小补丁 | `list_files`, `read_file`, `write_file` |
| Reviewer | 只读复查；通过或打回（最多 1 次） | `list_files`, `read_file` |

```text
Planner → Editor → Reviewer
              ↑____|  （仅 1 次打回）
                 ↓ pass
           结束并留下 git 工作区改动（框架收 git_patch）
```

B1 的三角色指令写在配方的 `target.system_prompt` 里；准备阶段由框架写入 seed 工作区的 `prompts/system.md`。B2 把冻结花名册放在候选 `team.yaml`，演进只改共享 `prompts/system.md` 和 `skills/repository_repair/SKILL.md`。

## 角色消息格式

B1 单会话里角色切换时，把下列 JSON 写入可见上下文（字段名保持稳定，便于以后接到 AgentTeams 消息）。

### Planner → Editor：`repair_plan`

```json
{
  "schema": "corsi.swebench.team.repair_plan.v1",
  "role": "planner",
  "summary": "一句话说明要修的行为",
  "root_cause_hypothesis": "简短假设",
  "target_files": ["relative/path.py"],
  "intended_change": "每个目标文件要改什么",
  "acceptance_checks": ["改后应满足的可读检查点（非跑测）"],
  "out_of_scope": ["明确不改的内容"],
  "confidence": 0.0
}
```

- `target_files` 尽量少；优先已用 `read_file` 看过的路径。
- 禁止填写具体 instance id 或整段现成 patch。
- `confidence` 为 0–1 的主观置信度，仅供 Reviewer 参考。

### Reviewer → Editor：`repair_review`（打回）

```json
{
  "schema": "corsi.swebench.team.repair_review.v1",
  "role": "reviewer",
  "verdict": "reject",
  "issues": [
    {
      "severity": "missing_file|unrelated_edit|plan_mismatch|incomplete_check|other",
      "detail": "具体问题",
      "suggested_fix": "Editor 应如何改"
    }
  ],
  "must_touch_files": ["optional/path.py"],
  "must_not_touch_files": ["optional/other.py"]
}
```

### Reviewer 通过：`repair_review`

```json
{
  "schema": "corsi.swebench.team.repair_review.v1",
  "role": "reviewer",
  "verdict": "pass",
  "issues": [],
  "notes": "可选：仍存疑但可结束的点"
}
```

- 全题最多 **1 次** `reject`；第二次 Reviewer 必须 `pass` 或指出无法在工具约束下完成并结束。
- Reviewer 不得调用 `write_file`。
- Editor 收到 `reject` 后只处理 `issues`，不重新发明大范围重构。

## 配方入口

| 配方 | 用途 |
| --- | --- |
| [../swebench/jiuwenswarm-baseline-smoke.yaml](../swebench/jiuwenswarm-baseline-smoke.yaml) | 单智能体冻结评测（官方） |
| [../swebench/jiuwenswarm-component-smoke.yaml](../swebench/jiuwenswarm-component-smoke.yaml) | 单智能体组件演进（官方） |
| [jiuwenswarm-session-team-baseline-smoke.yaml](jiuwenswarm-session-team-baseline-smoke.yaml) | 单会话三角色冻结评测 |
| [jiuwenswarm-session-team-component-smoke.yaml](jiuwenswarm-session-team-component-smoke.yaml) | 单会话三角色组件演进（Worker=`acp`） |
| [jiuwenswarm-predefined-team-baseline-smoke.yaml](jiuwenswarm-predefined-team-baseline-smoke.yaml) | 原生固定团队冻结评测 |
| [jiuwenswarm-predefined-team-component-smoke.yaml](jiuwenswarm-predefined-team-component-smoke.yaml) | 原生固定团队组件演进（Worker=`acp`） |

### baseline vs component

- **baseline**：只起 Target → patch → 官方评分。  
- **component**：另需 **Worker** 改 prompt/skill；本目录 component 配方使用 `execution: acp`（统一 ACP 传输协议，已退役旧版 `broker` 执行与专有 `corsi-jiuwenswarm` 镜像）。

评分依赖 `swebench==4.1.0`、`pyarrow`，镜像 **linux/amd64**。

```sh
export DOCKER_DEFAULT_PLATFORM=linux/amd64

run_baseline () {
  local cfg="$1" out="$2"
  uv run corsi evaluate --config "$cfg" --output "$out" 2>&1 | tee "${out}.console.log"
  mv "${out}.console.log" "$out/console.log"
}
run_baseline "examples/swebench/jiuwenswarm-baseline-smoke.yaml" local_runs/swarm_rsi/baseline-smoke
run_baseline "examples/swarm_rsi/jiuwenswarm-session-team-baseline-smoke.yaml" local_runs/swarm_rsi/session-team-baseline-smoke
run_baseline "examples/swarm_rsi/jiuwenswarm-predefined-team-baseline-smoke.yaml" local_runs/swarm_rsi/predefined-team-baseline-smoke
```

## 演进对象（component）

| 资源 | 是否可编 | 说明 |
| --- | --- | --- |
| `prompts/system.md` | ✅ | seed 工作区文件；内容来自配方 `system_prompt` |
| `skills/repository_repair/SKILL.md` | ✅ | 官方 seed |
| `team.yaml` | ❌ | B2 冻结花名册，Worker 不可见 |

## 路线图

1. **B1 / `session-team`**：同一会话内定死三角色；对照官方 baseline smoke。  
2. **B2 / `predefined-team`**：原生 `team.work.normal` 与固定 `predefined_members`。  
3. **B3 / `build-team`**：`build_team` 消融。

## 明确不做（本阶段）

- 不等待上游 one-shot Team 入口；B2 由 CO-RSI 自建 `runtime/run_team.py`
- 不启用 SwarmFlow、动态 `build_team` 或 spawn
- 不按 instance id 写死补丁
- 不引入 shell / 仓内跑测
