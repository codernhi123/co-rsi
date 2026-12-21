.PHONY: help lint test st

PYTHON ?= uv run --no-sync python
BASE ?= HEAD
ST_BASE ?= upstream/develop

help:
	@echo "Targets:"
	@echo "  make lint   Run diff-aware CodeCheck (BASE=$(BASE)), repo/arch checks, and selection rule checks"
	@echo "  make test   Run scoped unit tests for local changes via select_ut.py"
	@echo "  make st     Run scoped local system tests with xdist & content cache (ST_BASE=$(ST_BASE), ST_ARGS=--no-cache)"

lint:
	$(PYTHON) scripts/agent_lint/python_rules.py --base $(BASE)
	$(PYTHON) scripts/agent_lint/check.py
	$(PYTHON) scripts/select_ut.py --check-rules --light
	$(PYTHON) scripts/select_st.py --check-rules --light

test:
	$(PYTHON) scripts/select_ut.py --run $(UT_ARGS)

st:
	$(PYTHON) scripts/select_st.py --run-local --base $(ST_BASE) --head HEAD $(ST_ARGS)
