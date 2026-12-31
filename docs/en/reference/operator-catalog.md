# Built-in operators

Stage operator names registered in `corsi.orchestration.registry.builtin_registry()` (99 total). See [Built-in orchestrators and algorithms](orchestrator-catalog.md) for orchestrators.

| Stage | Name | Implementation | Summary |
| --- | --- | --- | --- |
| diagnose | `ace_playbook_reflector` | [ACEPlaybookReflector](../../../corsi/algorithm/ace/operators/diagnose/ace_playbook_reflector.py) | Structured diagnosis template; subclasses supply method instructions. |
| diagnose | `ace_reflection` | [ACEReflectionDiagnoser](../../../corsi/algorithm/ace/operators/diagnose/ace_reflection_diagnoser.py) | Structured diagnosis template; subclasses supply method instructions. |
| diagnose | `adas_meta_agent` | [ADASMetaAgent](../../../corsi/algorithm/adas/operators/diagnose/adas_meta_agent.py) | Meta Agent proposing, self-reflecting, and debugging agentic architec... |
| diagnose | `ahe_debugger` | [AHEDebugger](../../../corsi/algorithm/ahe/operators/diagnose/ahe_debugger.py) | Interpret public Train evidence for the selected parent. |
| diagnose | `arbor_planner` | [ArborPlanner](../../../corsi/algorithm/arbor/operators/diagnose/arbor_planner.py) | Managed Arbor planner covering Observe/Ideate/Select planning. |
| diagnose | `artifact_agent_diagnoser` | [ArtifactAgentDiagnoser](../../../corsi/orchestration/operator/diagnose/artifact.py) | Optional UID-isolated Worker protocol, independent of the task domain. |
| diagnose | `artifact_diagnoser` | [ArtifactDiagnoser](../../../corsi/orchestration/operator/diagnose/artifact.py) | Structured diagnosis template; subclasses supply method instructions. |
| diagnose | `artifact_joint_agent_diagnoser` | [JointArtifactAgentDiagnoser](../../../corsi/orchestration/operator/diagnose/joint_artifact.py) | Optional UID-isolated Worker protocol, independent of the task domain. |
| diagnose | `autosaddler_diagnoser` | [AutoSaddlerDiagnoser](../../../corsi/algorithm/autosaddler/operators/diagnose/autosaddler_diagnoser.py) | Managed DiagnoseOperator serving AutoSaddler patch diagnosis. |
| diagnose | `darwinx_analyzer` | [DarwinXAnalyzer](../../../corsi/algorithm/darwinx/operators/diagnose/darwinx_analyzer.py) | Managed DarwinX DiagnoseOperator covering candidate analysis. |
| diagnose | `dgm_reflection` | [DGMDiagnose](../../../corsi/algorithm/dgm/operators/diagnose/dgm_reflection.py) | Reflect on a selected DGM archive parent (or post-improve comparison)... |
| diagnose | `evo_harness_reflection` | [EvoHarnessReflector](../../../corsi/algorithm/evo_harness/operators/diagnose/evo_harness_reflection.py) | Reflect on completed Train executions and emit candidate topic propos... |
| diagnose | `gepa_reflection` | [GEPAReflectionDiagnoser](../../../corsi/algorithm/gepa/operators/diagnose/gepa_reflection_diagnoser.py) | Structured diagnosis template; subclasses supply method instructions. |
| diagnose | `harness2_proposer` | [Harness2Proposer](../../../corsi/algorithm/harness2/operators/diagnose/harness2_proposer.py) | Managed DiagnoseOperator serving Harness² Propose. |
| diagnose | `hybrid_coplay_diagnose` | [HybridCoPlayDiagnoser](../../../corsi/orchestration/operator/diagnose/hybrid_coplay_diagnose.py) | Train-only attribution across official, self, and hybrid modes with false-kill masking. |
| diagnose | `hyperagents_meta_reflect` | [HyperAgentsMetaDiagnose](../../../corsi/algorithm/hyperagents/operators/diagnose/hyperagents_meta_reflect.py) | Self-referential Meta Agent reflection operator for HyperAgents (DGM-H). |
| diagnose | `jev_slice_diagnoser` | [JevSliceDiagnoser](../../../corsi/algorithm/model_harness_rsi/operators/diagnose/jev_slice_diagnoser.py) | Blinded evidence analyzer synthesizing Piccolo KL/flip guards, Self-H... |
| diagnose | `memevolve_analyzer` | [MemEvolveAnalyzer](../../../corsi/algorithm/memevolve/operators/diagnose/analyzer.py) | Reverse-engineer current memory architecture and Train evidence into ... |
| diagnose | `meta_harness_diagnose` | [MetaHarnessDiagnose](../../../corsi/algorithm/meta_harness/operators/diagnose/meta_harness_diagnose.py) | Analyze the Meta-Harness experience filesystem and produce a structur... |
| diagnose | `miprov2_proposer` | [MIPROv2Proposer](../../../corsi/algorithm/miprov2/operators/diagnose/miprov2_proposer.py) | GroundedProposer and DatasetSummaryGenerator wrapped as a managed Dia... |
| diagnose | `modular_rsi_diagnoser` | [ModularRSIContrastDiagnoser](../../../corsi/algorithm/modular_rsi/operators/diagnose/modular_rsi_diagnoser.py) | Contrast diagnosis operator for ModularRSI. |
| diagnose | `opro_history` | [OPROHistoryDiagnoser](../../../corsi/algorithm/opro/operators/diagnose/opro_history_diagnoser.py) | Interpret public Train evidence for the selected parent. |
| diagnose | `raw_passthrough` | [RawPassthrough](../../../corsi/orchestration/operator/diagnose/raw_passthrough.py) | Interpret public Train evidence for the selected parent. |
| diagnose | `skilladam_memory` | [IssueTracker](../../../corsi/algorithm/skilladam/operators/diagnose/memory.py) | Update SkillAdam MomentumTracker memory after each paired Train gate ... |
| diagnose | `skillopt_reflection` | [SkillOptDiagnose](../../../corsi/algorithm/skillopt/operators/diagnose/skillopt_reflection.py) | Interpret public Train evidence for the selected parent. |
| diagnose | `structured_rca_diagnoser` | [StructuredRCADiagnoser](../../../corsi/orchestration/operator/diagnose/structured_rca_diagnoser.py) | Default structured diagnosis with optional read-only history. |
| diagnose | `textgrad_backward` | [TextGradBackwardDiagnoser](../../../corsi/algorithm/textgrad/operators/diagnose/textgrad_backward.py) | Compute per-sample textual gradients (two-hop chain rule or one-hop... |
| diagnose | `wallace_digester` | [WallaceDigester](../../../corsi/algorithm/wallace/operators/diagnose/wallace_digester.py) | Stateless digester that produces Archive-backed Train episode digests using an ephemeral in-memory DB. |
| experience | `facts_only` | [FactsOnlyExperience](../../../corsi/orchestration/experience/summary.py) | Helper class that provides a standard way to create an ABC using |
| experience | `model_summary` | [ModelExperience](../../../corsi/orchestration/experience/summary.py) | Helper class that provides a standard way to create an ABC using |
| filter | `ace_playbook_guard` | [ACEPlaybookGuard](../../../corsi/algorithm/ace/operators/filter/ace_playbook_guard.py) | Check whether a candidate may proceed to formal evaluation. |
| filter | `ahe_manifest_filter` | [AHEManifestFilter](../../../corsi/algorithm/ahe/operators/filter/ahe_manifest_filter.py) | Validate a candidate using the resolved Recipe Scope and comparison c... |
| filter | `gepa_minibatch_guard` | [GEPAMinibatchGuard](../../../corsi/algorithm/gepa/operators/filter/gepa_minibatch_guard.py) | Check whether a candidate may proceed to formal evaluation. |
| filter | `harness_policy_guard` | [HarnessPolicyGuard](../../../corsi/orchestration/operator/filter/harness_policy_guard.py) | Validate evolved harness files against Scope, size bounds, and config... |
| filter | `jev_hook_live_guard` | [JevHookLiveGuard](../../../corsi/algorithm/model_harness_rsi/operators/filter/jev_hook_live_guard.py) | Validates LiteAgent + System-1 JEV middleware hooks, schema, and live... |
| filter | `jev_prob_guard` | [JevProbAndLatencyGuard](../../../corsi/algorithm/model_harness_rsi/operators/filter/jev_prob_guard.py) | Self-HPO `fire_gate` style live probe screening broken probability di... |
| filter | `novelty_and_minibatch_guard` | [NoveltyAndMinibatchGuard](../../../corsi/orchestration/operator/filter/novelty_and_minibatch_guard.py) | Check whether a candidate may proceed to formal evaluation. |
| filter | `resource_guard` | [ResourceGuard](../../../corsi/orchestration/operator/filter/resource_guard.py) | Validate a candidate using the resolved Recipe Scope and comparison c... |
| filter | `rrsi_critic` | [RRSICritic](../../../corsi/algorithm/rrsi/operators/filter/rrsi_critic.py) | Check whether a candidate may proceed to formal evaluation. |
| filter | `task_function_filter` | [TaskFunctionFilter](../../../corsi/orchestration/operator/filter/task_function.py) | Check whether a candidate may proceed to formal evaluation. |
| filter | `wallace_package_guard` | [WallacePackageGuard](../../../corsi/algorithm/wallace/operators/filter/wallace_package_guard.py) | Enforce Wallace RSI static checks, safety rules, and package resolution before evaluation. |
| gate | `ahe_attribution_gate` | [AHEAttributionGate](../../../corsi/algorithm/ahe/operators/gate/ahe_attribution_gate.py) | Admit candidates using comparable formal evaluation results. |
| gate | `group_lexicographic` | [GroupLexicographic](../../../corsi/orchestration/operator/gate/group_lexicographic.py) | Admit candidates using comparable formal evaluation results. |
| gate | `hybrid_coplay_gate` | [HybridCoPlayGate](../../../corsi/orchestration/operator/gate/hybrid_coplay_gate.py) | Stateless multi-task Validation admission across official, self, and hybrid modes. |
| gate | `model_rsi_retention_cost_gate` | [RetentionCostGate](../../../corsi/algorithm/model_harness_rsi/operators/gate/retention_cost_gate.py) | Admit candidates using comparable formal evaluation results. |
| gate | `noise_tolerant_gate` | [NoiseTolerantGate](../../../corsi/orchestration/operator/gate/noise_tolerant_gate.py) | Admit candidates within a bounded noise tolerance while blocking hard... |
| gate | `population_admission_gate` | [PopulationAdmissionGate](../../../corsi/algorithm/gepa/operators/gate/population_admission_gate.py) | Admit candidates using comparable formal evaluation results. |
| gate | `retention_cost_gate` | [RetentionCostGate](../../../corsi/orchestration/operator/gate/retention_cost_gate.py) | Admit candidates using comparable formal evaluation results. |
| gate | `rrsi_gate` | [RRSIGate](../../../corsi/algorithm/rrsi/operators/gate/rrsi_gate.py) | Admit candidates using comparable formal evaluation results. |
| gate | `simple_hillclimb_gate` | [SimpleHillclimbGate](../../../corsi/orchestration/operator/gate/simple_hillclimb_gate.py) | Admit candidates using comparable formal evaluation results. |
| gate | `task_function_gate` | [TaskFunctionGate](../../../corsi/orchestration/operator/gate/task_function.py) | Admit candidates using comparable formal evaluation results. |
| optimize | `ace_playbook` | [ACEPlaybookMutator](../../../corsi/algorithm/ace/operators/optimize/ace_playbook_mutator.py) | Managed patch execution template with strategy extension points. |
| optimize | `ace_playbook_updater` | [ACEPlaybookUpdater](../../../corsi/algorithm/ace/operators/optimize/ace_playbook_updater.py) | Managed patch execution template with strategy extension points. |
| optimize | `adas_code_applier` | [ADASCodeApplier](../../../corsi/algorithm/adas/operators/optimize/adas_code_applier.py) | Apply the ADAS Meta Agent's proposed file operations directly to Cand... |
| optimize | `agentic_mutator` | [AgenticMutator](../../../corsi/orchestration/operator/optimize/agentic_mutator.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `ahe_agentic_mutator` | [AHEAgenticMutator](../../../corsi/algorithm/ahe/operators/optimize/ahe_agentic_mutator.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `ahe_liteagent_mutator` | [AHELiteAgentMutator](../../../corsi/algorithm/ahe/operators/optimize/ahe_liteagent_mutator.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `arbor_executor` | [ArborAgenticExecutor](../../../corsi/algorithm/arbor/operators/optimize/arbor_executor.py) | Hypothesis-bound Coding Agent Executor operating inside CO-RSI's isol... |
| optimize | `artifact_agent` | [ArtifactAgent](../../../corsi/orchestration/operator/optimize/artifact.py) | Optional UID-isolated Worker protocol, independent of the task domain. |
| optimize | `artifact_patch` | [ArtifactPatch](../../../corsi/orchestration/operator/optimize/artifact.py) | Managed patch execution template with strategy extension points. |
| optimize | `artifact_single_agent` | [ArtifactSingleAgent](../../../corsi/orchestration/operator/optimize/artifact_single.py) | Task-role isolation with optional role-specific Worker command bindings. |
| optimize | `artifact_single_patch` | [ArtifactSinglePatch](../../../corsi/orchestration/operator/optimize/artifact_single.py) | Managed patch execution template with strategy extension points. |
| optimize | `autosaddler_editor` | [AutoSaddlerEditor](../../../corsi/algorithm/autosaddler/operators/optimize/autosaddler_editor.py) | Managed OptimizeOperator supporting deterministic multi-parent compos... |
| optimize | `dc_curator` | [Curator](../../../corsi/algorithm/dynamic_cheatsheet/operators/optimize/curator.py) | DC-Cumulative Curator updating standalone cheatsheet files or inline ... |
| optimize | `direct_llm_patch` | [DirectLLMPatch](../../../corsi/orchestration/operator/optimize/direct_llm_patch.py) | Generate one ordered batch of UTF-8 file operations. |
| optimize | `evo_harness_curator` | [EvoHarnessCurator](../../../corsi/algorithm/evo_harness/operators/optimize/evo_harness_curator.py) | Compile batch proposals and failure patterns into topic and general S... |
| optimize | `evoprompt_evolver` | [EvoPromptEvolver](../../../corsi/algorithm/evoprompt/operators/optimize/evoprompt_evolver.py) | Apply EvoPrompt evolutionary operators (paraphrase, GA, DE) to one ed... |
| optimize | `gepa_instruction` | [GEPAInstructionMutator](../../../corsi/algorithm/gepa/operators/optimize/gepa_instruction_mutator.py) | Managed patch execution template with strategy extension points. |
| optimize | `harness2_editor` | [Harness2Editor](../../../corsi/algorithm/harness2/operators/optimize/harness2_editor.py) | Managed OptimizeOperator materializing structured Harness² file edits with skill autotriggering. |
| optimize | `memevolve_generator` | [MemEvolveGenerator](../../../corsi/algorithm/memevolve/operators/optimize/proposal.py) | Evolve LiteAgent Python Memory Rail architectures or legacy declarati... |
| optimize | `meta_harness_agentic_proposer` | [MetaHarnessAgenticProposer](../../../corsi/algorithm/meta_harness/operators/optimize/meta_harness_agentic_proposer.py) | Materialize full Meta-Harness experience filesystem under state/ for... |
| optimize | `meta_prompt_repair` | [MetaPromptRepair](../../../corsi/orchestration/operator/optimize/meta_prompt_repair.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `miprov2_composer` | [MIPROv2PromptComposer](../../../corsi/algorithm/miprov2/operators/optimize/miprov2_composer.py) | Deterministically compose selected (instruction, demo_set) pairs into... |
| optimize | `model_recipe_optimizer` | [ModelRecipeOptimizer](../../../corsi/algorithm/model_harness_rsi/operators/optimize/model_recipe_optimizer.py) | Mutates training recipe files inside Scope and invokes managed `ctx.t... |
| optimize | `modular_rsi_editor` | [ModularRSIEditor](../../../corsi/algorithm/modular_rsi/operators/optimize/modular_rsi_editor.py) | Managed OptimizeOperator supporting both LLM edits and deterministic... |
| optimize | `native_agent` | [NativeOptimize](../../../corsi/orchestration/operator/optimize/native_agent.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `opro_text` | [OPROTextOptimizer](../../../corsi/algorithm/opro/operators/optimize/opro_text.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `rrsi_patch` | [RRSIPatch](../../../corsi/algorithm/rrsi/operators/optimize/rrsi_patch.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `skilladam_proposal` | [SkillProposal](../../../corsi/algorithm/skilladam/operators/optimize/proposal.py) | Generate Stage 0 cold-start skills or bounded iterative unified diffs... |
| optimize | `skillopt_update` | [SkillOptOptimize](../../../corsi/algorithm/skillopt/operators/optimize/skillopt_update.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `targeted_component_mutator` | [TargetedComponentMutator](../../../corsi/orchestration/operator/optimize/targeted_component_mutator.py) | Modify the candidate through Scope-checked file capabilities. |
| optimize | `textgrad_updater` | [TextGradOptimizer](../../../corsi/algorithm/textgrad/operators/optimize/textgrad_updater.py) | Apply Textual Gradient Descent (TGD) updates to editable UTF-8 text... |
| optimize | `wallace_agent_proposer` | [WallaceAgentProposer](../../../corsi/algorithm/wallace/operators/optimize/wallace_proposer.py) | ReAct agent proposer with draft/edit/commit tools and research subagents for Wallace RSI. |
| rollout | `ace_task_stream_sampler` | [ACETaskStreamSampler](../../../corsi/algorithm/ace/operators/rollout/ace_task_stream_sampler.py) | Plan Train execution or request compatible recorded evidence. |
| rollout | `cached_failure_sampler` | [CachedFailureSampler](../../../corsi/orchestration/operator/rollout/cached_failure_sampler.py) | Plan Train execution or request compatible recorded evidence. |
| rollout | `full_or_random_sampler` | [FullOrRandomSampler](../../../corsi/orchestration/operator/rollout/full_or_random_sampler.py) | Plan Train execution or request compatible recorded evidence. |
| rollout | `gepa_minibatch_sampler` | [GEPAMinibatchSampler](../../../corsi/algorithm/gepa/operators/rollout/gepa_minibatch_sampler.py) | Plan Train execution or request compatible recorded evidence. |
| select | `ace_current_selector` | [ACECurrentSelector](../../../corsi/algorithm/ace/operators/select/ace_current_selector.py) | Helper class that provides a standard way to create an ABC using |
| select | `agent_tree_selector` | [AgentTreeSelector](../../../corsi/orchestration/operator/select/agent_tree_selector.py) | Optional UID-isolated Worker protocol, independent of the task domain. |
| select | `ahe_current_selector` | [AHECurrentSelector](../../../corsi/algorithm/ahe/operators/select/ahe_current_selector.py) | Helper class that provides a standard way to create an ABC using |
| select | `batch_function_selector` | [BatchFunctionSelector](../../../corsi/orchestration/operator/select/batch_function.py) | Call function(versions, history, *, count, ctx, **parameters). |
| select | `darwinx_complementary_selector` | [DarwinXComplementarySelector](../../../corsi/algorithm/darwinx/operators/select/darwinx_complementary_selector.py) | Select single or complementary parent pair from RunState retained records. |
| select | `dgm_archive_selector` | [DGMArchiveSelector](../../../corsi/algorithm/dgm/operators/select/dgm_archive_selector.py) | Select one parent from the DGM archive using score and child-count we... |
| select | `gepa_pareto_selector` | [GEPAParetoSelector](../../../corsi/algorithm/gepa/operators/select/gepa_pareto_selector.py) | Helper class that provides a standard way to create an ABC using |
| select | `greedy_best` | [GreedyBest](../../../corsi/orchestration/operator/select/greedy_best.py) | Helper class that provides a standard way to create an ABC using |
| select | `hyperagents_parent_selector` | [HyperAgentsParentSelector](../../../corsi/algorithm/hyperagents/operators/select/hyperagents_parent_selector.py) | Select one parent from the HyperAgents archive using dynamic top-k mi... |
| select | `latest_accepted` | [LatestAccepted](../../../corsi/orchestration/operator/select/latest_accepted.py) | Helper class that provides a standard way to create an ABC using |
| select | `pareto_selector` | [ParetoSelector](../../../corsi/orchestration/operator/select/pareto_selector.py) | Helper class that provides a standard way to create an ABC using |
| select | `wallace_wrs_selector` | [WallaceWRSSelector](../../../corsi/algorithm/wallace/operators/select/wallace_wrs_selector.py) | Select a drawable Wallace RSI parent node via Weighted Random Sampling (WRS). |
