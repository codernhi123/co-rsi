---
description: CO-RSI JavaScript CodeCheck 规则（参考 openJiuwen JS 通用编程规范，全本地执行）
---

# JavaScript CodeCheck 规则

本规范参考 [openJiuwen JavaScript 语言通用编程规范](https://gitcode.com/openJiuwen/community/blob/main/contribute/style-guide/openJiuwen-JavaScript-coding-style-guide.md) 制定，适用于仓库内原生 JavaScript / CJS / MJS 文件。所有检查与前端测试均在开发者本地执行（不纳入 PR CI），Python UT 保持零真实 Node.js 依赖。

本地增量自动门禁为 `make lint`（Biome 2.6 + `scripts/agent_lint/js_rules.py` + Python/规则校验，默认 `--base HEAD`，提 PR 前传 `BASE=upstream/develop`，Stop hook 复用同一引擎）。格式化执行 `npm run format`，从 ESM 源码重打包经典 IIFE 执行 `npm run build`。单行确需豁免时使用 `// js-lint-disable-line <RULE_ID>` 或上一行 `// js-lint-disable-next-line <RULE_ID>`。

## 工具分工

- **Biome（`biome.json`）**：启用时统一接管 JS/CSS/JSON 的格式规范（2 空格缩进、120 列、分号、`useSingleVarDeclarator`、`noMultiAssign`、`noVar`、`useConst`、`noWith`、`noProto`、`noPrototypeBuiltins`、`noGlobalEval`、`noDoubleEquals` 等），以 `--diagnostic-level=error` 阻断报错（避免存量 CSS 特异性 warning 误拦截）。
- **`js_rules.py`**：保留 Biome 未覆盖的 openJiuwen 专属 `JS.CODE.*` 规则、`node --check` 语法校验、`index.html` 与 `deploy.py` 资源清单校验，以及 `FE_BUNDLE_STALE` 产物哈希防漂移校验；在无 `biome.json` 环境下自动回退启用 `JS.FMT.*` 轻量检查。
- **生成产物（`GENERATED_BUNDLES`）**：`corsi/lab/static/app.js` 与 `corsi/lab/static/model-settings.js` 由 `corsi/lab/frontend/build.mjs`（esbuild classic IIFE）生成，跳过行级风格与 Biome 检查，但仍强制执行 `node --check` 与 `FE_BUNDLE_STALE` 一致性校验；`corsi/lab/frontend/` 仅作本地开发与构建源码，排除在 wheel 与 Docker 分发之外。
- **测试目录分工**：工作台前端单测与 Playwright 冒烟位于 `tests/frontend/{unit,browser}/`（`make test` 聚合选测，纯前端单测/冒烟亦可直接 `npm test` / `npm run test:browser`，覆盖独立与插件统一的 Agent 首页、`#/new` `#experimentBee` 与 `#assistantMessages` 会话视图契约）；插件适配层测试保留在 `tests/plugins/rsi_lab/`（`host_bridge`、`rsi_lab_native`、`rsi_lab_cli`）。两个目录均纳入 Biome 与 `js_rules.py` 检查范围。

## 自动静态拦截规则

| 规则码 | openJiuwen 对应 | 约束 | 作用范围 |
| --- | --- | --- | --- |
| `JS.SYNTAX` | 语法基础 | `node --check` 整文件语法校验（缺 Node 时显式报 `JS_NODE_MISSING`，不静默放行） | 全量变更 JS/CJS/MJS（含生成 bundle） |
| `BIOME.*` | 格式与常见语义 | `biome check --diagnostic-level=error`（含 JS/CSS/JSON） | 变更的受管前端源码与测试（`corsi/lab/`、`plugins/rsi-lab/`、`tests/frontend/`、`tests/plugins/rsi_lab/`，排除生成 bundle） |
| `JS.FMT.2.1` | 规则 2.1 | 禁止 Tab 缩进（采用 2 个空格缩进；`biome.json` 启用时交由 Biome） | 生产与测试 JS（无 Biome 时回退） |
| `JS.FMT.2.2` | 规则 2.2 | 行宽不超过 120 字符（含 URL/命令的注释及纯字符串错误提示豁免） | 生产 JS（无 Biome 时回退） |
| `JS.FMT.2.5` | 规则 2.5 | 条件与循环语句不得写成单行 | 生产 JS（无 Biome 时回退） |
| `JS.FMT.2.8` | 规则 2.8 | 多个变量定义或多次赋值语句不得写在同一行（`for (...)` 循环头例外） | 生产 JS（无 Biome 时回退） |
| `JS.FMT.2.9` | 规则 2.9 | 行尾禁止多余空格 | 生产 JS（无 Biome 时回退） |
| `JS.CODE.3.1` | 规则 3.1 | 禁止使用 `var`，优先 `const`，需重赋值使用 `let`，避免隐式全局变量 | 生产与测试 JS（增量行） |
| `JS.CODE.3.3` | 规则 3.3 | 禁止封装基本类型（`new Boolean`、`new Number`、`new String`） | 生产与测试 JS（增量行） |
| `JS.CODE.3.4` | 规则 3.4 | 禁止使用 `with` | 生产与测试 JS（增量行） |
| `JS.CODE.3.6` | 规则 3.6 | 禁止 IE 条件注释（`/*@cc_on`、`/*@if`、`/*@set`） | 生产与测试 JS（增量行） |
| `JS.CODE.3.7` | 规则 3.7 | 禁止修改内置对象原型（`Array`、`Object`、`String` 等 `.prototype` 赋值） | 生产与测试 JS（增量行） |
| `JS.CODE.3.8` | 规则 3.8 | 禁止在实例上直接调用 `Object.prototype` 方法，改用 `Object.prototype.<fn>.call(...)` 或 `Object.hasOwn(...)` | 生产与测试 JS（增量行） |
| `JS.CODE.3.9` | 规则 3.9 | 禁止使用 `__proto__`（改用 `Object.getPrototypeOf`） | 生产与测试 JS（增量行） |
| `JS.CODE.3.10` | 规则 3.10 | 禁止使用 `new Function(...)` 构造器及 `eval(...)` | 生产与测试 JS（增量行） |
| `JS.CODE.3.15` | 建议 3.15 | 禁止使用 `new Array(...)` / `new Object()`（改用 `[]` / `{}`） | 生产与测试 JS（增量行） |
| `FE_ASSET_MISSING` | 资源契约 | `corsi/lab/static/index.html` 引用的本地静态资源必须真实存在 | 静态页面变更时 |
| `FE_DEPLOY_MANIFEST` | 分发契约 | `index.html` 引用的本地静态资源必须登记于 `plugins/rsi-lab/deploy.py` 的 `REQUIRED_FILES`（含 `tokens.css` / `fonts.css`） | 静态页面/部署变更时 |
| `FE_BUNDLE_STALE` | 产物一致性 | `corsi/lab/frontend/build.mjs --check` 内存重打包 SHA-256 必须与 `corsi/lab/static/{app,model-settings}.js` 一致 | 触及 `frontend/` 或生成产物时 |

## 人工自检边界

以下条目无法由零依赖轻量静态检查器完全判定，修改 JavaScript 代码时另须人工自检：

- **命名（规则 1.1–1.5、建议 1.6）**：使用正确英文拼写，严禁拼音，尽量少用缩写（常见词 `ctx`/`req`/`resp` 及循环变量 `i`/`j` 例外）；类名、枚举名、命名空间使用 `UpperCamelCase`；变量名、方法名、参数名使用 `lowerCamelCase`；静态常量与枚举值使用 `UPPER_SNAKE_CASE`；布尔变量避免否定语义并添加 `is`/`has`/`can`/`should` 等前缀。
- **格式与控制流（规则 2.3/2.4/2.6/2.7/2.9/2.10、建议 2.11）**：遵循大括号换行约定；条件与循环体即使只有一条语句也使用大括号；`switch` 的 `case`/`default` 缩进一层；长表达式换行时运算符放行末；关键字、操作符与逗号周围空格一致；表达式语句以分号结尾；新文件优先使用单引号（修改既有文件时优先与原文件风格保持一致）。
- **语义与安全（规则 3.2/3.5/3.16/3.17、建议 3.11–3.14 及本仓安全底线）**：块内使用函数表达式定义函数；控制 `this` 使用边界；优先使用模板字符串拼接；数组遍历用 `for...of`，对象遍历用 `for...in`；避免 DOM 闭包循环引用；警惕浮点数直接等值比较。同时遵守本仓安全要求：使用严格相等 `===`/`!==`，动态内容写入 `innerHTML` 前必须经过 `escapeHtml` 清洗。
