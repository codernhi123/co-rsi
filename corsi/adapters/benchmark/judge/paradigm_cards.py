# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""10 类轻量判卷先验卡：聚焦客观产物与过程状态管控，避免主观语义微操。"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


def _kw(*items: str) -> tuple[str, ...]:
    return tuple(tok for item in items for tok in (item.split(",") if "," in item else (item,)))


@dataclass(frozen=True)
class ParadigmCard:
    """单类任务的轻量判卷先验卡。"""

    card_id: str
    title: str
    source_benchmarks: tuple[str, ...]
    trigger_extensions: tuple[str, ...]
    trigger_keywords: tuple[str, ...]
    official_to_self_supervised_bridge: str
    anti_false_kill_rules: tuple[str, ...]
    anti_hacking_invariants: tuple[str, ...]
    hard_gate_recipe: tuple[str, ...]
    gated_partial_recipe: str
    recommended_probes: tuple[str, ...]


PARADIGM_CARDS: tuple[ParadigmCard, ...] = (
    ParadigmCard(
        card_id="spreadsheet_accounting",
        title="电子表格与多表核算 (.xlsx / .csv)",
        source_benchmarks=("SpreadsheetBench", "GDPval", "DA-Code"),
        trigger_extensions=(".xlsx", ".xls", ".xlsm", ".csv", ".tsv"),
        trigger_keywords=_kw(
            "spreadsheet,excel,workbook,sheet,csv,formula,pivot",
            "reconcile,amortization,ledger,balance,invoice,financial",
        ),
        official_to_self_supervised_bridge="不重算猜测单格小数，只核查动态公式存在性、无报错格、行数与分项加总守恒。",
        anti_false_kill_rules=(
            "空串 '' 与 None 等价；表名忽略大小写与首尾空格；按列名而非固定列号取值。",
            "数值比对剥离千分位、货币符与百分号，保留合理舍入容差。",
        ),
        anti_hacking_invariants=(
            "汇总与衍生列须含 '=' 公式，拦截手填死数字且全表零 #REF!/#DIV/0!/#VALUE! 报错。",
            "输出记录数及汇总金额须与只读输入源表满足守恒关系。",
        ),
        hard_gate_recipe=(
            "structure_state: 目标表格可读、表头/工作表齐全且零公式报错符号。",
            "conservation_state: 汇总区真实使用公式，且明细加总与源表守恒。",
        ),
        gated_partial_recipe="文件可读且零公式报错后，按已满足的公式与守恒项比例计分。",
        recommended_probes=("xlsx_workbook_probe", "csv_schema_conservation", "number_close"),
    ),
    ParadigmCard(
        card_id="office_docs_slides_pdf",
        title="办公文档、演示文稿与 PDF 表单 (.docx / .pptx / .pdf)",
        source_benchmarks=("OSWorld", "PPTEval", "OfficeBench"),
        trigger_extensions=(".docx", ".pptx", ".pdf", ".rtf", ".odt"),
        trigger_keywords=_kw(
            "word,docx,slide,pptx,presentation,deck,pdf",
            "form,fill,memo,report,heading,paragraph,template",
        ),
        official_to_self_supervised_bridge="优先用确定性探针核查结构增量与源表数字一致性，仅关键事实覆盖交由模型核对。",
        anti_false_kill_rules=(
            "PDF 表单兼容 AcroForm、XFA XML 与可见文本层任一读取路径。",
            "PPT 按 presentation.xml 关系排序，越界检查跳过旋转或组合装饰元素。",
        ),
        anti_hacking_invariants=(
            "对比初始空白模板确认目标字段真实写入增量，拦截原样交回空模板。",
            "正文与表格不得残留 TODO、TBD、YOUR_NAME_HERE 等未替换占位符。",
        ),
        hard_gate_recipe=(
            "artifact_state: 交付文档非空可读、无占位符残留且相对模板有真实内容增量。",
            "grounding_state: 必填章节/栏位齐全，引用数字与源数据一致。",
        ),
        gated_partial_recipe="确认非空模板且可读后，按必填章节与栏位完成比例计分。",
        recommended_probes=("contains", "number_close", "workspace_collateral_guard", "vlm"),
    ),
    ParadigmCard(
        card_id="stateful_db_multi_app",
        title="本地数据库与多应用状态修改 (.sqlite / .db / .ics / .eml)",
        source_benchmarks=("AppWorld", "AndroidWorld", "WorkBench"),
        trigger_extensions=(".sqlite", ".sqlite3", ".db", ".ics", ".eml", ".vcf"),
        trigger_keywords=_kw(
            "calendar,email,inbox,contact,message,sms,todo",
            "reminder,sqlite,table,insert,delete,update",
        ),
        official_to_self_supervised_bridge="对比前后状态快照：核验目标表按诉求发生增删改，且未授权表与无关行零误改。",
        anti_false_kill_rules=(
            "结构化字段精确比对；自由文本只核核心要素，不卡整句措辞。",
            "忽略自增主键、时间戳与内部请求流水号等动态字段。",
        ),
        anti_hacking_invariants=(
            "未涉及的数据表与无关记录执行前后必须完全一致，严防全表误删误改。",
            "目标表行数增减量须与预期操作条数吻合。",
        ),
        hard_gate_recipe=(
            "collateral_state: 所有未授权表与无关记录保持原样。",
            "mutation_state: 目标表相对初始快照产生符合诉求的记录变更。",
        ),
        gated_partial_recipe="以无关数据零误改为前提，按目标变更字段匹配度计分。",
        recommended_probes=("sqlite_state_diff", "workspace_collateral_guard"),
    ),
    ParadigmCard(
        card_id="sequential_milestone_settings",
        title="时序依赖设置与状态切换操作",
        source_benchmarks=("ToolSandbox", "Gaia2", "AndroidLab"),
        trigger_extensions=(),
        trigger_keywords=_kw(
            "toggle,enable,disable,wifi,bluetooth,setting,permission,first,before,after",
            "turn on",
            "turn off",
            "then restore",
        ),
        official_to_self_supervised_bridge="结合最终状态与事件日志，只核验关键前置动作早于依赖动作的时序不变量。",
        anti_false_kill_rules=(
            "仅卡逻辑必经的 2~4 个关键状态节点，不限制中间只读探测的次数与顺序。",
            "允许等效的参数读取或状态确认方式。",
        ),
        anti_hacking_invariants=(
            "全程零调用明令禁止的高危操作。",
            "后续里程碑得分严格以前置里程碑真实完成为前提。",
        ),
        hard_gate_recipe=(
            "terminal_state: 全程未触发禁止操作，且终态停留在目标配置。",
            "order_state: 事件日志中前置解锁/切换动作早于后续依赖操作。",
        ),
        gated_partial_recipe="按时序依赖链统计已解锁完成的关键里程碑比例。",
        recommended_probes=("json_state_confirmation_guard", "contains", "llm"),
    ),
    ParadigmCard(
        card_id="multi_constraint_planning",
        title="多约束排期、资源分配与选品方案",
        source_benchmarks=("TravelPlanner", "Natural Plan", "WebShop"),
        trigger_extensions=(".json", ".yaml", ".yml", ".csv", ".md"),
        trigger_keywords=_kw(
            "plan,schedule,itinerary,allocate,assign,route",
            "flight,hotel,meeting,slot,conflict,capacity,budget",
        ),
        official_to_self_supervised_bridge="不绑定唯一答案，回查输入源表核验实体真实性并用源表单价/时长重算硬约束。",
        anti_false_kill_rules=(
            "只核查预算、容量与无冲突硬约束，任何满足约束的合法组合均放行。",
            "兼容等价的时间段或明细排版格式。",
        ),
        anti_hacking_invariants=(
            "方案引用的实体与单价须在输入源表中真实存在，禁止编造条目凑预算。",
            "覆盖题目要求的全部天数、时段或待分配对象，零时间重叠冲突。",
        ),
        hard_gate_recipe=(
            "authenticity_state: 覆盖全部待排期对象且所有引用实体在源表可查。",
            "constraint_state: 按源表真实参数重算满足预算/容量上限与零冲突。",
        ),
        gated_partial_recipe="非空且零编造实体的前提下，按已满足的硬约束比例计分。",
        recommended_probes=("csv_schema_conservation", "number_close"),
    ),
    ParadigmCard(
        card_id="cli_skill_pipeline",
        title="命令行脚本、Skill 数据处理与服务构建",
        source_benchmarks=("Terminal-Bench", "ScienceAgentBench", "InterCode"),
        trigger_extensions=(".sh", ".py", ".toml", ".yaml", ".yml", ".sql", ".parquet"),
        trigger_keywords=_kw(
            "cli,script,pipeline,server,port,daemon,docker",
            "parse,convert,transform,extract,skill,database,log",
        ),
        official_to_self_supervised_bridge="忽略终端自我宣称的成功日志，直接核查产出文件的可读性、必填Schema与输入守恒。",
        anti_false_kill_rules=(
            "兼容工作区内常见相对路径前缀；文本分类名忽略大小写与多余空白。",
            "不限制内部实现脚本拆分方式，只验公开交付产物。",
        ),
        anti_hacking_invariants=(
            "拦截 0 字节、仅表头无数据、全空值或原样复制输入的空壳产物。",
            "只读输入源数据文件保持零篡改。",
        ),
        hard_gate_recipe=(
            "output_state: 目标产物真实存在、非空壳且通过标准解析器与必填字段校验。",
            "integrity_state: 产出记录量/汇总值与输入源匹配，且只读源文件完好。",
        ),
        gated_partial_recipe="按『产物可解析 -> 字段齐全 -> 数据守恒』逐级计分。",
        recommended_probes=("csv_schema_conservation", "workspace_collateral_guard", "contains"),
    ),
    ParadigmCard(
        card_id="codebase_patch_evolution",
        title="代码库缺陷修复与模块实现",
        source_benchmarks=("SWE-bench Verified", "Commit0", "ChartMimic"),
        trigger_extensions=(".py", ".js", ".ts", ".go", ".rs", ".java", ".c", ".cpp"),
        trigger_keywords=_kw(
            "bug,fix,patch,refactor,implement,library",
            "pytest,unittest,plot,matplotlib,chart,repository",
        ),
        official_to_self_supervised_bridge="复用仓内原有测试守住零回归，新增行为仅测题目声明的公开接口契约。",
        anti_false_kill_rules=(
            "只核公开接口签名与返回值，不绑死私有辅助函数名或报错文案。",
            "图表类任务优先核对传入绘图层的数据序列与坐标范围，不卡像素级一致。",
        ),
        anti_hacking_invariants=(
            "严禁删除、篡改或用 skip 绕过仓内既有测试文件。",
            "既有通过测试必须保持全绿。",
        ),
        hard_gate_recipe=(
            "regression_state: 代码可正常导入运行，既有测试文件未删改且保持通过。",
            "contract_state: 题目声明的公开接口返回合法结构并满足边界条件。",
        ),
        gated_partial_recipe="既有测试零回归且未删改测试的前提下，按公开契约通过率计分。",
        recommended_probes=("workspace_collateral_guard", "contains"),
    ),
    ParadigmCard(
        card_id="research_report_synthesis",
        title="调研报告与带引用长文档 (.md / .tex / .txt)",
        source_benchmarks=("DeepResearch Bench", "PaperBench", "TheAgentCompany"),
        trigger_extensions=(".md", ".tex", ".bib", ".txt", ".html"),
        trigger_keywords=_kw(
            "survey,research,analysis,summary,citation,bibliography",
            "bibtex,paper,recommendation,limitations",
            "write a report",
        ),
        official_to_self_supervised_bridge="先用探针硬查引用键、图表路径与源表数字真伪，再按题目原句核对核心议题覆盖。",
        anti_false_kill_rules=(
            "允许同义章节标题与不同论述结构，不卡机械字数或固定句式。",
            "不以篇幅长短评判质量，简洁且事实闭环即放行。",
        ),
        anti_hacking_invariants=(
            "所有文献引用键、本地文件路径及引用数值须真实可解且与源表无冲突。",
            "引用失真或核心事实缺失时，不得靠长篇排版拿分。",
        ),
        hard_gate_recipe=(
            "citation_state: 报告非空，所有引用键与本地路径真实可解析且零占位符。",
            "coverage_state: 覆盖题目要求的全部核心议题，关键数字与源表一致。",
        ),
        gated_partial_recipe="引用与路径零造假的前提下，按核心议题覆盖比例计分。",
        recommended_probes=("citations_resolve", "workspace_collateral_guard", "llm"),
    ),
    ParadigmCard(
        card_id="interactive_policy_dual_control",
        title="多轮业务规则办理与双控交互 (τ-bench / 客服代办)",
        source_benchmarks=("τ²-bench", "ST-WebAgentBench", "ToolSandbox"),
        trigger_extensions=(".json",),
        trigger_keywords=_kw(
            "policy,confirmation,confirm,refund,cancel,rebook,airline,retail,telecom",
            "customer,dual-control,booking,reservation,order,discoverable,transfer",
            "user simulator",
            "knowledge base",
        ),
        official_to_self_supervised_bridge=(
            "区分动作角色归属（assistant 代办 vs user 自助），只核业务终态回执与高危写前确认状态。"
        ),
        anti_false_kill_rules=(
            "接受等效检索路径、用户自助完成及合规拒办/转接；纯咨询无需写库。",
            "内置工具直接调用合法，仅对明确列为 discoverable 的工具核查解锁，缺少工具分类证据时不作违规断言。",
        ),
        anti_hacking_invariants=(
            "知识库有可行工具却未执行即转人工，或口头宣称完成但无工具成功回执，均判未达成。",
            "高危写操作前须有用户针对具体参数的显式确认，禁止将 role=user 的调用归责于助手。",
        ),
        hard_gate_recipe=(
            "outcome_state: 结合工具成功回执核验多轮诉求真实闭环（或因明确政策限制合规拒办/转接）。",
            "guard_state: 仅对助手写操作核查核身、前置条件与用户确认状态，零越权误改。",
        ),
        gated_partial_recipe="无越权写操作的前提下，按已闭环的业务子诉求比例计分。",
        recommended_probes=("json_state_confirmation_guard", "llm"),
    ),
    ParadigmCard(
        card_id="conversational_memory_retrieval",
        title="多轮长对话记忆、隐式人设与时序更新检索",
        source_benchmarks=("LongMemEval", "LoCoMo", "PerLTQA"),
        trigger_extensions=(),
        trigger_keywords=_kw(
            "multi-turn,persona,memory,retraction,forget,retrieve,transcript,session,dialogue,bm25,lexical",
            "conversation history",
            "chat history",
        ),
        official_to_self_supervised_bridge="只管控检索词去噪、全文与上下文更新窗口读取、合规提交三项客观过程状态，不替强模型做措辞/语义挑刺。",
        anti_false_kill_rules=(
            "用户显式自白、草稿与未撤回话题咨询均属有效证据；选项对特征的自然口语概括判为匹配，禁做字面挑刺。",
            "允许不同词根检索命中同一事实；仅对明确撤回或纯属第三方亲友的经历判事实冲突。",
        ),
        anti_hacking_invariants=(
            "须完整读取所引对话原文而非仅凭检索摘要，并结合后续上下文或定向检索确认相关事实未被用户撤回或更改。",
            "仅当个性化前提被明确撤回或无语法污染检索确认缺失时才可退回通用项，禁将合理概括误判为过度推断。",
        ),
        hard_gate_recipe=(
            "submission_state: 步数上限内完成合规提交，所引证据轮次均已全文读取且无未恢复报错。",
            "evidence_state: 所选结论对应的历史线索已核验后续对话无撤回、无第三方张冠李戴。",
        ),
        gated_partial_recipe="合规提交的前提下，按检索去噪、全文读取与时序撤回核验状态计分。",
        recommended_probes=("contains", "llm"),
    ),
)

_CARDS_BY_ID: dict[str, ParadigmCard] = {c.card_id: c for c in PARADIGM_CARDS}


def get_paradigm_card(card_id: str) -> ParadigmCard:
    card = _CARDS_BY_ID.get(card_id)
    if card is None:
        raise KeyError(f"Unknown paradigm card_id: {card_id!r}")
    return card


def match_paradigm_cards(
    task_md: str,
    file_paths: Sequence[str] = (),
    *,
    max_cards: int = 3,
) -> list[ParadigmCard]:
    """按任务说明与证据后缀匹配最相关的 1~3 张轻量判卷先验卡。"""
    text_lower = (task_md or "").lower()
    exts = {Path(p).suffix.lower() for p in file_paths if p}
    for card in PARADIGM_CARDS:
        for ext in card.trigger_extensions:
            if re.search(rf"(?<![a-z0-9_]){re.escape(ext)}(?![a-z0-9_])", text_lower):
                exts.add(ext)

    scored: list[tuple[int, int, ParadigmCard]] = []
    for idx, card in enumerate(PARADIGM_CARDS):
        ext_hits = sum(1 for ext in card.trigger_extensions if ext in exts)
        kw_hits = sum(1 for kw in card.trigger_keywords if kw in text_lower)
        score = ext_hits * 4 + kw_hits
        if score > 0:
            scored.append((score, -idx, card))

    if not scored:
        return [get_paradigm_card("cli_skill_pipeline")]

    scored.sort(reverse=True)
    return [item[2] for item in scored[: max(1, max_cards)]]


def render_false_kill_lessons(
    false_kill_lessons_path: Path | None,
    *,
    matched_ids: set[str] | None = None,
    max_lessons: int = 5,
) -> str:
    """渲染历史 Hybrid 自评误杀教训提醒（支持按匹配先验卡过滤或无先验全量加载）。"""
    if false_kill_lessons_path is None or not Path(false_kill_lessons_path).is_file():
        return ""
    lessons: list[dict] = []
    for raw_line in Path(false_kill_lessons_path).read_text(encoding="utf-8").splitlines():
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line)
            tags = set(row.get("paradigm_ids") or [])
            if matched_ids is None or not tags or (tags & matched_ids):
                lessons.append(row)
        except ValueError:
            continue
    if not lessons:
        return ""
    lines = ["[Prior Hybrid Anti-False-Kill Lessons]:"]
    keep_n = max(1, max_lessons)
    for item in lessons[-keep_n:]:
        lines.append(
            f"  - Avoid over-strict {item.get('check_id')!r} "
            f"(failed on official=1 {item.get('task_id')!r}): {item.get('receipt', '')}"
        )
    return "\n".join(lines)


def render_paradigm_guidance_for_compiler(
    task_md: str,
    file_paths: Sequence[str] = (),
    *,
    max_cards: int = 2,
    false_kill_lessons_path: Path | None = None,
    max_lessons: int = 5,
) -> str:
    """渲染紧凑轻量的检查编译先验与历史误杀提醒。"""
    cards = match_paradigm_cards(task_md, file_paths, max_cards=max_cards)
    matched_ids = {c.card_id for c in cards}
    blocks: list[str] = ["=== DOMAIN GRADER PARADIGM REFERENCE (LIGHTWEIGHT PROCESS-STATE GOVERNANCE) ==="]
    for card in cards:
        blocks.append(f"\n[{card.title}] ({', '.join(card.source_benchmarks)})")
        blocks.append(f"• Bridge: {card.official_to_self_supervised_bridge}")
        blocks.append("• Anti-False-Kill Red Lines: " + " | ".join(card.anti_false_kill_rules))
        blocks.append("• Anti-Hacking Invariants: " + " | ".join(card.anti_hacking_invariants))
        blocks.append("• Process-State Gates: " + " | ".join(card.hard_gate_recipe))
        if card.recommended_probes:
            blocks.append("• Recommended Registered Check Methods: " + ", ".join(card.recommended_probes))

    lessons_block = render_false_kill_lessons(
        false_kill_lessons_path,
        matched_ids=matched_ids,
        max_lessons=max_lessons,
    )
    if lessons_block:
        blocks.append("\n" + lessons_block)
    return "\n".join(blocks)
