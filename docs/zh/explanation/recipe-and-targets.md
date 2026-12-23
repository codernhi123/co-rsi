# 极简 Recipe 与目标对象模型

Co-RSI 将用户入口从上百行底层清单收口到约 15 行声明式 `recipe.yaml`，通过三层确定性覆盖、`HarnessCapabilities` 与 `target.kind` 分界把极简配置展开为可审计、可恢复的冻结配方。

---

## 一、为什么把配置收口为极简 Recipe

若要求用户直接在实验文件中枚举六阶段算子、运行时镜像摘要、预算策略与 Scope 细节，不仅上手成本高，也很难阻止非法组合进入执行期。Co-RSI 让组件各自维护默认参数，由 `corsi plan` 在运行前静默展开并输出字段溯源（`provenance`），避免在启动容器或消耗模型预算之后才暴露配置冲突。

```yaml
name: searchqa-gepa

target:
  kind: agent
  backend: liteagent

orchestrator:
  preset: gepa

evaluation:
  benchmark:
    use: searchqa
    profile: smoke
```

---

## 二、覆盖优先级与 Target / Scope 分界

展开配置严格遵循**用户显式配置 > 算法 Preset / 数据 Profile > 组件默认值**三层覆盖规则；同一入口按 `target.kind` 区分演进对象，并在 `ScopeGuard` 校验边界后才提交不可变候选快照：

| 维度 | `target.kind: agent` | `target.kind: workspace` |
| --- | --- | --- |
| **典型对象** | Agent 系统提示词、Skill、组件清单与受控 Harness 资源 | Python/C++ 工程源码、策略脚本或结构化文本产物 |
| **核心适配器** | `AgentTarget` + `AgentWorker`（委托 `Harness` 执行） | `WorkspaceTarget` + `LocalCommandBenchmark`（或领域评估器） |
| **典型案例** | `searchqa`、`aime`、`hello_world` | `workspace_quickstart`、`cannbench`、`paper_refinement` |
| **可编辑边界** | `scope.editable` 限定模块或文件路径（如 `prompts/system.md`） | `scope.editable` 限定工程内允许改动的文件（如 `seed/solution.py`） |

`corsi plan --config <yaml> --format json` 会在不启动容器、不建立运行目录、不触发模型调用的前提下完成静态装配，输出算法成熟度、编排器与六阶段算子、演进对象、三级 Scope、数据集规模、镜像摘要标识、模型环境变量与全部字段溯源 8 项信息。

---

## 三、能力收敛与失效拒绝边界

1. **能力声明收口于 Harness 注册表**：`HarnessCapabilities` 在 [corsi/harness/](../../../corsi/harness/) 统一声明 `supports_target`、`supports_worker`、`supports_session` 与 `supports_source_build`，避免各适配器分散硬编码分支。
2. **前置兼容性 fail-closed**：当用户选择的 `orchestrator.preset`（例如仅演进 Skill 的 `skillopt`）与目标未声明的资产冲突，或尝试编辑 `readonly` / `no_access` 路径时，`corsi plan` 与 `ScopeGuard` 均会在落盘或写回前直接拒绝并给出具体原因。
3. **版本与配置指纹锚定**：展开结果与检查点固定记录 `schema_version` 与 `corsi_version`，使中断恢复能验证兼容性而不受外部默认配置后续修改影响。

源码入口：[实验装配](../../../corsi/application/experiment.py) · [组合解析](../../../corsi/application/recipe/composition.py) · [Harness 能力表](../../../corsi/harness/registry.py)

---

**继续阅读** · [Co-RSI 架构](architecture.md) · [运行身份、调度、租约与恢复](execution-and-recovery.md) · [实验配置参考](../reference/experiment-config.md)
