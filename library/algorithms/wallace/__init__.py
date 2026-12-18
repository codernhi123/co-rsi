# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native Wallace RSI tree-search harness-evolution algorithm for CO-RSI.

Reference repository:
    URL: https://github.com/openJiuwen-ai/agent-core
    Version: branch ``feat/agent-proposer`` (commit ``943fcdf4dff49067aa3caa1c2a778ba2b96d9408``)
    Core reference files (under ``openjiuwen/rsi/harness_rsi/wallace_harness/``):
        - ``tree_engine.py`` (search loop, proposal dispatch, held-out selection)
        - ``ingredient/{tree,wrs,episodes,placement,held_out,busy,config,evidence}.py``
          (search tree, WRS & focus-task sampling, adaptive power-of-two triage,
          climb-up & blank-root placement, held-out scoring)
        - ``agent_proposer.py`` and ``proposer_core/{react,edit_tools,surfaces,apply_changes,
          static_checks,lineage,search_tree,notes,hypothesis,explanation,repair,
          final_turn,research_cap,compaction,agent_log,api_reference,prompt}.py``
          (ReAct proposer, 5 rails, 5 edit tools, static checks, note writers)
        - ``proposer_core/system_prompts/{agent_prompt,hypothesis_prompt,explanation_prompt}.py``
        - ``subagent_core/{research,task_tool,config,system_prompt}.py``
          (read-only research subagent over ``proposer.db`` and harness snapshots)
        - ``digester_core/{cleaner,raw_evidence,assemble,digesters,database,system_prompt}.py``
          (deterministic log cleaner, digester swarm, 5-table STRICT SQLite WAL store)
        - ``benchmarks/swebench.py`` (benchmark-specific test-output log rules)
"""

from .orchestrator import Orchestrator, normalize_config, prepare, validate_loop

__all__ = ["Orchestrator", "normalize_config", "prepare", "validate_loop"]
