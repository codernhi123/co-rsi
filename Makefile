.PHONY: help lint test test-pr test-st preflight release-check

PYTHON ?= uv run --no-sync python
BASE ?= HEAD
PR_BASE ?= upstream/develop

help:
	@echo "Targets:"
	@echo "  make lint            Run diff-aware CodeCheck (Python + JS/Biome, BASE=$(BASE)), arch checks, and selection rules"
	@echo "  make test            Run scoped unit tests (Python UT + frontend JS) for local changes (ARGS=...)"
	@echo "  make test-pr         Run scoped unit tests for branch + workspace from merge-base (PR_BASE=$(PR_BASE), ARGS=...)"
	@echo "  make test-st         Run scoped local system tests with xdist & content cache (PR_BASE=$(PR_BASE), ARGS=--no-cache)"
	@echo "  make preflight       Run fast offline packaging audit and isolated wheel smoke checks"
	@echo "  make release-check   Run release-mode gates, catalog check, and preflight (pass RELEASE_ARGS='--online --dist-dir dist')"

lint:
	$(PYTHON) scripts/agent_lint/python_rules.py --base $(BASE)
	$(PYTHON) scripts/agent_lint/js_rules.py --base $(BASE)
	$(PYTHON) scripts/agent_lint/check.py
	$(PYTHON) scripts/verify_docs.py --check
	$(PYTHON) scripts/select_ut.py --check-rules --light
	$(PYTHON) scripts/select_st.py --check-rules --light
	$(PYTHON) scripts/select_fe.py --check-rules

test:
	$(PYTHON) scripts/select_ut.py --run $(ARGS)
	$(PYTHON) scripts/select_fe.py --run $(FE_ARGS)

test-pr:
	$(PYTHON) scripts/select_ut.py --run --base $(PR_BASE) --head HEAD $(ARGS)

test-st:
	$(PYTHON) scripts/select_st.py --run-local --base $(PR_BASE) --head HEAD $(ARGS)

preflight:
	$(PYTHON) scripts/dependency_mode.py --check
	$(PYTHON) scripts/build_example_archives.py --check
	$(PYTHON) scripts/release_preflight.py $(PREFLIGHT_ARGS)

release-check:
	$(PYTHON) scripts/dependency_mode.py --check --mode release
	$(PYTHON) scripts/agent_lint/check.py
	$(PYTHON) scripts/verify_docs.py --check
	$(PYTHON) scripts/build_example_archives.py --check
	$(PYTHON) scripts/release_preflight.py --mode release $(RELEASE_ARGS)
