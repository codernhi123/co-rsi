# Built-in operators

Stage operator names registered in `corsi.kernel.registry.builtin_registry()` (81 total). See [Built-in orchestrators and algorithms](orchestrator-catalog.md) for orchestrators.

| Stage | Name | Implementation | Summary |
| --- | --- | --- | --- |
| diagnose | `ace_playbook_reflector` | [ACEPlaybookReflector](../../../library/algorithms/ace/operators/diagnose/ace_playbook_reflector.py) | Structured diagnosis template; subclasses supply method instructions. |
| diagnose | `ace_reflection` | [ACEReflectionDiagnoser](../../../library/algorithms/ace/operators/diagnose/ace_reflection_diagnoser.py) | Structured diagnosis template; subclasses supply method instructions. |
| diagnose | `adas_meta_agent` | [ADASMetaAgent](../../../library/algorithms/adas/operators/diagnose/adas_meta_agent.py) | Meta Agent proposing, self-reflecting, and debugging agentic architec... |
| diagnose | `ahe_debugger` | [AHEDebugger](../../../library/algorithms/ahe/operators/diagnose/ahe_debugger.py) | Interpret public Train evidence for the selected parent. |
| diagnose | `arbor_coordinator` | [ArborCoordinator](../../../library/algorithms/arbor/operators/diagnose/arbor_coordinator.py) | Managed Arbor Coordinator covering Plan (Observe/Ideate/Select), Dist... |
| diagnose | `artifact_agent_diagnoser` | [ArtifactAgentDiagnoser](../../../library/common/operators/diagnose/artifact.py) | Optional UID-isolated Worker protocol, independent of the task domain. |
| diagnose | `artifact_diagnoser` | [ArtifactDiagnoser](../../../library/common/operators/diagnose/artifact.py) | Structured diagnosis template; subclasses supply method instructions. |
| diagnose | `artifact_joint_agent_diagnoser` | [JointArtifactAgentDiagnoser](../../../library/common/operators/diagnose/joint_artifact.py) | Optional UID-isolated Worker protocol, independent of the task domain. |
| diagnose | `autosaddler_analyst` | [AutoSaddlerAnalyst](../../../library/algorithms/autosaddler/operators/diagnose/autosaddler_analyst.py) | Managed DiagnoseOperator serving AutoSaddler's evolve, diagnose_patch... |
| diagnose | `darwinx_proposer` | [DarwinXProposer](../../../library/algorithms/darwinx/operators/diagnose/darwinx_proposer.py) | Managed DarwinX Diagnose operator covering analyze, merge_plan, verdi... |
| diagnose | `dgm_reflection` | [DGMDiagnose](../../../library/algorithms/dgm/operators/diagnose/dgm_reflection.py) | Reflect on a selected DGM archive parent (or post-improve comparison)... |
| diagnose | `evo_harness_reflection` | [EvoHarnessReflector](../../../library/algorithms/evo_harness/operators/diagnose/evo_harness_reflection.py) | Reflect on completed Train executions and emit candidate topic propos... |
| diagnose | `gepa_reflection` | [GEPAReflectionDiagnoser](../../../library/algorithms/gepa/operators/diagnose/gepa_reflection_diagnoser.py) | Structured diagnosis template; subclasses supply method instructions. |
| diagnose | `harness2_improver` | [Harness2Improver](../../../library/algorithms/harness2/operators/diagnose/harness2_improver.py) | Managed DiagnoseOperator serving Harness² Propose, Compose, Blind Select, Reflect, and Consolidate. |
| diagnose | `hyperagents_meta_reflect` | [HyperAgentsMetaDiagnose](../../../library/algorithms/hyperagents/operators/diagnose/hyperagents_meta_reflect.py) | Self-referential Meta Agent reflection operator for HyperAgents (DGM-H). |
| diagnose | `jev_slice_diagnoser` | [JevSliceDiagnoser](../../../library/algorithms/model_harness_rsi/operators/diagnose/jev_slice_diagnoser.py) | Blinded evidence analyzer synthesizing Piccolo KL/flip guards, Self-H... |
| diagnose | `meta_harness_diagnose` | [MetaHarnessDiagnose](../../../library/algorithms/meta_harness/operators/diagnose/meta_harness_diagnose.py) | Analyze the Meta-Harness experience filesystem and produce a structur... |
| diagnose | `modular_rsi_analyzer` | [ModularRSIAnalyzer](../../../library/algorithms/modular_rsi/operators/diagnose/modular_rsi_analyzer.py) | Multi-mode managed DiagnoseOperator for ModularRSI. |
| diagnose | `opro_history` | [OPROHistoryDiagnoser](../../../library/algorithms/opro/operators/diagnose/opro_history_diagnoser.py) | Interpret public Train evidence for the selected parent. |
| diagnose | `raw_passthrough` | [RawPassthrough](../../../library/common/operators/diagnose/raw_passthrough.py) | Interpret public Train evidence for the selected parent. |
| diagnose | `skillopt_reflection` | [SkillOptDiagnose](../../../library/algorithms/skillopt/operators/diagnose/skillopt_reflection.py) | Interpret public Train evidence for the selected parent. |
| diagnose | `structured_rca_diagnoser` | [StructuredRCADiagnoser](../../../library/common/operators/diagnose/structured_rca_diagnoser.py) | Default structured diagnosis with optional read-only history. |
| experience | `facts_only` | [FactsOnlyExperience](../../../library/common/experience/summary.py) | Helper class that provides a standard way to create an ABC using |
| experience | `model_summary` | [ModelExperience](../../../library/common/experience/summary.py) | Helper class that provides a standard way to create an ABC using |
| filter | `ace_playbook_guard` | [ACEPlaybookGuard](../../../library/algorithms/ace/operators/filter/ace_playbook_guard.py) | Check whether a candidate may proceed to formal evaluation. |
| filter | `ahe_manifest_filter` | [AHEManifestFilter](../../../library/algorithms/ahe/operators/filter/ahe_manifest_filter.py) | Validate a candidate using the resolved Recipe Scope and comparison c... |
| filter | `gepa_minibatch_guard` | [GEPAMinibatchGuard](../../../library/algorithms/gepa/operators/filter/gepa_minibatch_guard.py) | Check whether a candidate may proceed to formal evaluation. |
| filter | `harness_policy_guard` | [HarnessPolicyGuard](../../../library/common/operators/filter/harness_policy_guard.py) | Validate evolved harness files against Scope, size bounds, and config... |
| filter | `jev_hook_live_guard` | [JevHookLiveGuard](../../../library/algorithms/model_harness_rsi/operators/filter/jev_hook_live_guard.py) | Validates LiteAgent + System-1 JEV middleware hooks, schema, and live... |
| filter | `jev_prob_guard` | [JevProbAndLatencyGuard](../../../library/algorithms/model_harness_rsi/operators/filter/jev_prob_guard.py) | Self-HPO `fire_gate` style live probe screening broken probability di... |
| filter | `novelty_and_minibatch_guard` | [NoveltyAndMinibatchGuard](../../../library/common/operators/filter/novelty_and_minibatch_guard.py) | Check whether a candidate may proceed to formal evaluation. |
| filter | `resource_guard` | [ResourceGuard](../../../library/common/operators/filter/resource_guard.py) | Validate a candidate using the resolved Recipe Scope and comparison c... |
| filter | `rrsi_critic` | [RRSICritic](../../../library/algorithms/rrsi/operators/filter/rrsi_critic.py) | Check whether a candidate may proceed to formal evaluation. |
| filter | `task_function_filter` | [TaskFunctionFilter](../../../library/common/operators/filter/task_function.py) | Check whether a candidate may proceed to formal evaluation. |
| gate | `ahe_attribution_gate` | [AHEAttributionGate](../../../library/algorithms/ahe/operators/gate/ahe_attribution_gate.py) | Admit candidates using comparable formal evaluation results. |
| gate | `group_lexicographic` | [GroupLexicographic](../../../library/common/operators/gate/group_lexicographic.py) | Admit candidates using comparable formal evaluation results. |
| gate | `model_rsi_retention_cost_gate` | [RetentionCostGate](../../../library/algorithms/model_harness_rsi/operators/gate/retention_cost_gate.py) | Admit candidates using comparable formal evaluation results. |
| gate | `noise_tolerant_gate` | [NoiseTolerantGate](../../../library/common/operators/gate/noise_tolerant_gate.py) | Admit candidates within a bounded noise tolerance while blocking hard... |
| gate | `population_admission_gate` | [PopulationAdmissionGate](../../../library/algorithms/gepa/operators/gate/population_admission_gate.py) | Admit candidates using comparable formal evaluation results. |
| gate | `retention_cost_gate` | [RetentionCostGate](../../../library/common/operators/gate/retention_cost_gate.py) | Admit candidates using comparable formal evaluation results. |
| gate | `rrsi_gate` | [RRSIGate](../../../library/algorithms/rrsi/operators/gate/rrsi_gate.py) | Admit candidates using comparable formal evaluation results. |
| gate | `simple_hillclimb_gate` | [SimpleHillclimbGate](../../../library/common/operators/gate/simple_hillclimb_gate.py) | Admit candidates using comparable formal evaluation results. |
| gate | `task_function_gate` | [TaskFunctionGate](../../../library/common/operators/gate/task_function.py) | Admit candidates using comparable formal evaluation results. |
| optimize | `ace_playbook` | [ACEPlaybookMutator](../../../library/algorithms/ace/operators/optimize/ace_playbook_mutator.py) | Managed patch execution template with strategy extension points. |
| optimize | `ace_playbook_updater` | [ACEPlaybookUpdater](../../../library/algorithms/ace/operators/optimize/ace_playbook_updater.py) | Managed patch execution template with strategy extension points. |
| optimize | `adas_code_applier` | [ADASCodeApplier](../../../library/algorithms/adas/operators/optimize/adas_code_applier.py) | Apply the ADAS Meta Agent's proposed file operations directly to Cand... |
| optimize | `agentic_mutator` | [AgenticMutator](../../../library/common/operators/optimize/agentic_mutator.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `ahe_agentic_mutator` | [AHEAgenticMutator](../../../library/algorithms/ahe/operators/optimize/ahe_agentic_mutator.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `ahe_liteagent_mutator` | [AHELiteAgentMutator](../../../library/algorithms/ahe/operators/optimize/ahe_liteagent_mutator.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `arbor_executor` | [ArborAgenticExecutor](../../../library/algorithms/arbor/operators/optimize/arbor_executor.py) | Hypothesis-bound Coding Agent Executor operating inside CO-RSI's isol... |
| optimize | `artifact_agent` | [ArtifactAgent](../../../library/common/operators/optimize/artifact.py) | Optional UID-isolated Worker protocol, independent of the task domain. |
| optimize | `artifact_patch` | [ArtifactPatch](../../../library/common/operators/optimize/artifact.py) | Managed patch execution template with strategy extension points. |
| optimize | `artifact_single_agent` | [ArtifactSingleAgent](../../../library/common/operators/optimize/artifact_single.py) | Task-role isolation with optional role-specific Worker command bindings. |
| optimize | `artifact_single_patch` | [ArtifactSinglePatch](../../../library/common/operators/optimize/artifact_single.py) | Managed patch execution template with strategy extension points. |
| optimize | `autosaddler_editor` | [AutoSaddlerEditor](../../../library/algorithms/autosaddler/operators/optimize/autosaddler_editor.py) | Managed OptimizeOperator supporting deterministic multi-parent compos... |
| optimize | `direct_llm_patch` | [DirectLLMPatch](../../../library/common/operators/optimize/direct_llm_patch.py) | Generate one ordered batch of UTF-8 file operations. |
| optimize | `evo_harness_curator` | [EvoHarnessCurator](../../../library/algorithms/evo_harness/operators/optimize/evo_harness_curator.py) | Compile batch proposals and failure patterns into topic and general S... |
| optimize | `evoprompt_evolver` | [EvoPromptEvolver](../../../library/algorithms/evoprompt/operators/optimize/evoprompt_evolver.py) | Apply EvoPrompt evolutionary operators (paraphrase, GA, DE) to one ed... |
| optimize | `gepa_instruction` | [GEPAInstructionMutator](../../../library/algorithms/gepa/operators/optimize/gepa_instruction_mutator.py) | Managed patch execution template with strategy extension points. |
| optimize | `harness2_editor` | [Harness2Editor](../../../library/algorithms/harness2/operators/optimize/harness2_editor.py) | Managed OptimizeOperator materializing structured Harness² file edits with skill autotriggering. |
| optimize | `meta_harness_agentic_proposer` | [MetaHarnessAgenticProposer](../../../library/algorithms/meta_harness/operators/optimize/meta_harness_agentic_proposer.py) | Materialize full Meta-Harness experience filesystem under state/ for... |
| optimize | `meta_prompt_repair` | [MetaPromptRepair](../../../library/common/operators/optimize/meta_prompt_repair.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `model_recipe_optimizer` | [ModelRecipeOptimizer](../../../library/algorithms/model_harness_rsi/operators/optimize/model_recipe_optimizer.py) | Mutates training recipe files inside Scope and invokes managed `ctx.t... |
| optimize | `modular_rsi_editor` | [ModularRSIEditor](../../../library/algorithms/modular_rsi/operators/optimize/modular_rsi_editor.py) | Managed OptimizeOperator supporting both LLM edits and deterministic... |
| optimize | `native_agent` | [NativeOptimize](../../../library/common/operators/optimize/native_agent.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `opro_text` | [OPROTextOptimizer](../../../library/algorithms/opro/operators/optimize/opro_text.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `rrsi_patch` | [RRSIPatch](../../../library/algorithms/rrsi/operators/optimize/rrsi_patch.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `skillopt_update` | [SkillOptOptimize](../../../library/algorithms/skillopt/operators/optimize/skillopt_update.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `targeted_component_mutator` | [TargetedComponentMutator](../../../library/common/operators/optimize/targeted_component_mutator.py) | Modify the candidate through Scope-checked file capabilities. |
| rollout | `ace_task_stream_sampler` | [ACETaskStreamSampler](../../../library/algorithms/ace/operators/rollout/ace_task_stream_sampler.py) | Plan Train execution or request compatible recorded evidence. |
| rollout | `cached_failure_sampler` | [CachedFailureSampler](../../../library/common/operators/rollout/cached_failure_sampler.py) | Plan Train execution or request compatible recorded evidence. |
| rollout | `full_or_random_sampler` | [FullOrRandomSampler](../../../library/common/operators/rollout/full_or_random_sampler.py) | Plan Train execution or request compatible recorded evidence. |
| rollout | `gepa_minibatch_sampler` | [GEPAMinibatchSampler](../../../library/algorithms/gepa/operators/rollout/gepa_minibatch_sampler.py) | Plan Train execution or request compatible recorded evidence. |
| select | `ace_current_selector` | [ACECurrentSelector](../../../library/algorithms/ace/operators/select/ace_current_selector.py) | Helper class that provides a standard way to create an ABC using |
| select | `agent_tree_selector` | [AgentTreeSelector](../../../library/common/operators/select/agent_tree_selector.py) | Optional UID-isolated Worker protocol, independent of the task domain. |
| select | `ahe_current_selector` | [AHECurrentSelector](../../../library/algorithms/ahe/operators/select/ahe_current_selector.py) | Helper class that provides a standard way to create an ABC using |
| select | `batch_function_selector` | [BatchFunctionSelector](../../../library/common/operators/select/batch_function.py) | Call function(versions, history, *, count, ctx, **parameters). |
| select | `dgm_archive_selector` | [DGMArchiveSelector](../../../library/algorithms/dgm/operators/select/dgm_archive_selector.py) | Select one parent from the DGM archive using score and child-count we... |
| select | `gepa_pareto_selector` | [GEPAParetoSelector](../../../library/algorithms/gepa/operators/select/gepa_pareto_selector.py) | Helper class that provides a standard way to create an ABC using |
| select | `greedy_best` | [GreedyBest](../../../library/common/operators/select/greedy_best.py) | Helper class that provides a standard way to create an ABC using |
| select | `hyperagents_parent_selector` | [HyperAgentsParentSelector](../../../library/algorithms/hyperagents/operators/select/hyperagents_parent_selector.py) | Select one parent from the HyperAgents archive using dynamic top-k mi... |
| select | `latest_accepted` | [LatestAccepted](../../../library/common/operators/select/latest_accepted.py) | Helper class that provides a standard way to create an ABC using |
| select | `pareto_selector` | [ParetoSelector](../../../library/common/operators/select/pareto_selector.py) | Helper class that provides a standard way to create an ABC using |
