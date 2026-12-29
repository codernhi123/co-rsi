---
description: CO-RSI 上游 OpenLiBing Python CodeCheck 人工自检规则（无法由本地 Linter 静态判定的部分）
---

# Python CodeCheck 人工自检规则

`G.FMT.02`（含 `# type: ignore` 行长 >120）/ `G.FMT.03` / `G.FMT.04` / `G.FMT.07`（含兼容导入块）/ `G.FMT.08` / `G.CTL.03` / `G.EXP.04` / `G.OPR.04` / `G.SER.03` / `G.PSL.03` / `G.FNM.03` / `G.FNM.05` / `G.FIO.01` / `G.FIO.05` / `G.TYP.08` / `G.ERR.07` / `G.ERR.09`（含模块前缀标准库异常）/ `G.ERR.11` / `G.ERR.13`（含 `asyncio.CancelledError` 与内置异常父子类）/ `G.TES.01` / `G.CLS.07`（含 stub 方法）/ `G.CLS.11` / `G.NAM.01`（含 `self.Attr`）/ `G.NAM.04` / `G.LOG.02`（含 `sys.stderr.write`）/ `G.VAR.03`（含局部 import 遮蔽）、`# noqa: SLF001/E731`、局部字典 `G.TYP.07` 与复杂度上限已收敛为统一增量入口 `make lint`（默认 `HEAD`，提 PR 前传 `BASE=upstream/develop`，即 `scripts/agent_lint/python_rules.py --base upstream/develop`，Stop hook 复用同一引擎；含 Ruff `E302`/`PLR0916`/`TRY203`/`PT012` 及可通过 `uv sync --group codecheck` 安装的 Pylint 白名单语义层），修改生产 `.py` 文件时另须人工自检以下无法静态完全判定的边界：

- **G.TYP.07（字典取值避免裸 `d[key]`）**：局部字典的无守卫动态索引已由 `python_rules.py` 拦截；对参数或外部传入字典，读取已知或动态键时也优先使用 `d.get(key)`、`for k, v in sorted(d.items()):` 或显式捕获 `KeyError`（即使在 `for k in sorted(d):` 循环内，直接 `d[k]` 仍会触发上游 CodeCheck 告警）。
- **G.ERR.13（仅在真正父异常前保留显式穿透守卫）**：只有后续 `except` 捕获的是**真正父异常**（如 `except ExecutionUncertain: raise` 后接 `except Exception:`）才允许显式重抛；若后续分支是不重叠的异常元组（如 `except BudgetExhausted: raise` 后接 `except FAILURES:`），须直接删除多余重抛分支（现已由 `python_rules.py` 拦截）。

```python
# ❌ 触发 G.TYP.07
for depth in sorted(depth_counts):
    counts = depth_counts[depth]

# ✅ 推荐写法
for depth, counts in sorted(depth_counts.items()):
    ...
```
