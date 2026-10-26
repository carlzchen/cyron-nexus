# Evaluation CLI (T61). The root Makefile is planner-owned, so this fragment provides the
# `make eval` entry without touching it:
#
#   make -f eval/scripts/Makefile eval SUITE=E2 DATASET=2026-10 PORTS=my_ports
#
# PORTS is a module[:factory] returning EvalPorts. Omit it for a pending dataset (the run is
# skipped) or when the suite is driven from tests.
PYTHON ?= uv run --all-packages --frozen python
SUITE ?= E2
DATASET ?= 2026-10
CONFIG ?=
PORTS ?=
OUT ?=
PERSIST ?= 1

.PHONY: eval

eval:
	$(PYTHON) -m eval.scripts.run_eval \
		--suite $(SUITE) --dataset $(DATASET) \
		$(if $(CONFIG),--config '$(CONFIG)') \
		$(if $(PORTS),--ports-module $(PORTS)) \
		$(if $(filter 0,$(PERSIST)),--no-persist) \
		$(if $(OUT),--out $(OUT))
