# Changelog

All notable changes to **Co-RSI** are documented in this file.

## [0.1.0] - Initial Public Release Baseline

### Highlights

- **Zero-Clone Self-Bootstrapping Package**: Installable as a single `corsi/` wheel supporting empty-directory execution via local content-addressed container builds (`corsi/substrate/container/`), cached digests, file-lock build deduplication, mirror/proxy passthrough (`CORSI_BASE_IMAGE_MIRROR`, `CORSI_PIP_INDEX_URL`, `CORSI_APT_MIRROR`), and managed credential-free Local Broker.
- **Agent + Workspace Dual Evolution Lines**:
  - **Agent evolution**: Pure offline starter project scaffolding via `corsi init` (targeting `searchqa` offline `smoke` profile) plus 21 official fetchable examples (`hello_world`, `searchqa`, `aime`, `workspace_quickstart`, etc.) with `LiteAgent` (GA) and `JiuwenSwarm` (GA).
  - **Workspace evolution**: New pure-Python `examples/workspace_quickstart/` (`GA + Fetch + Core`) powered by `WorkspaceTarget` and `LocalCommandBenchmark`.

### Added

- **Unified CLI Command Tree**: Added `corsi init`, `corsi harness {list,setup}`, `corsi image {list,build,prune}`, `corsi example {list,show,fetch}`, `--version`, standardized `--format json|text` formatting, and `[Experimental]` markers on `hotfix` and `meta-agent`.
- **Minimal Recipe & Provenance**: ~15-line `recipe.yaml` expansion following `User > Preset/Profile > Component Defaults` with `corsi plan` 8-part summary and per-field provenance tracking.
- **Six GA Algorithm Presets**: `gepa`, `ace`, `ahe`, `opro`, `rrsi`, and `skillopt` configurable via `orchestrator.preset` with pre-run compatibility validation.
- **Standalone RSI Lab Empty-Workspace Support**: `corsi-lab --no-agent` boots cleanly in any directory using packaged templates and static assets (`corsi/lab/static/`).
- **Standalone Archive Distribution & Verification**: Added `scripts/build_example_archives.py` (`SHA256SUMS.txt` generation/verification) and `scripts/release_preflight.py` enforcing the 13-item wheel/sdist boundary audit and out-of-repo smoke verification.

### Changed

- **Package & Module Architecture Convergence**: Flattened `src/corsi/`, `library/`, `adapters/`, `apps/`, `config/`, and `containers/` into 11 cohesive subpackages under `corsi/` (`contracts`, `substrate`, `kernel`, `algorithm`, `orchestration`, `harness`, `adapters`, `application`, `report`, `cli`, `lab`) with `corsi/application/catalog/` managing the external example catalog and automated AST boundary enforcement in `scripts/agent_lint/check.py`.
- **Unified Adapter Roles**: Introduced `AgentTarget`, `WorkspaceTarget`, `AgentWorker`, and `HarnessCapabilities` in `corsi/adapters/` and `corsi/harness/`, removing duplicated backend wrapper classes while preserving per-backend execution boundaries.
- **Separated Kernel vs Substrate**: Consolidated evaluation planning into `corsi/kernel/evaluation/`, dispatch into `corsi/kernel/dispatch/`, run-state locking into `corsi/kernel/state/`, and generic process supervision into `corsi/substrate/execution/`.
- **Dual-Mode Dependency & Version Single Source**: Established `corsi/__init__.py` as the single version source with `develop`/`release` dependency mode checking via `scripts/dependency_mode.py`.
- **Bilingual Four-Column Documentation**: Reorganized `docs/{zh,en}/` into Getting Started, Concepts, How-to, and Reference including [Support Matrix](docs/en/reference/support-matrix.md) and [中文支持矩阵](docs/zh/reference/support-matrix.md).

### Experimental & Known Issues

- **Experimental Algorithms**: `arbor`, `dgm`, `evo_harness`, `hgm`, `hyperagents`, `meta_harness`, and `model_harness_rsi` are shipped for research workflows and excluded from strict GA blocking guarantees unless core safety/packaging invariants are impacted.
- **Experimental Harnesses & Standalone Examples**: `codex`, `dsh`, `pi`, `claude`, `appworld`, `*-source` backends, `hotfix`, `meta-agent`, and domain standalone examples (`cannbench`, `swebench`, `terminal_bench`, `paper_refinement`, `jev_model_rsi`, arena games) remain Experimental and require optional dependencies or specialized host environments.
- **Apple Silicon Cross-Architecture Note**: `jiuwenswarm` pins `linux/amd64` + Python 3.12 runtime artifacts and runs via Docker emulation on Apple Silicon (`arm64`). Pure native Windows (outside WSL2 Ubuntu + Docker Desktop Linux containers) is unsupported.
