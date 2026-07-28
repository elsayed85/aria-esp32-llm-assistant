# ESP32-S3-AUDIO-Board — quick actions
# Usage: `make <target>`  (run `make` or `make help` to list everything)

# ---- config (override on the CLI, e.g. `make deploy PORT=/dev/cu.usbmodem1201`) ----
VENV     ?= .venv
PY       := $(VENV)/bin/python
MPREMOTE := $(VENV)/bin/mpremote
ESPTOOL  := $(VENV)/bin/esptool.py
PORT     ?= /dev/cu.usbmodem1101
FIRMWARE ?= firmware/voice_server.py
STATES   ?= firmware/states_gen.py
BACKUP   ?= refs/main_backup.py
DASH_URL ?= http://127.0.0.1:8000

MP := $(MPREMOTE) connect $(PORT)

.DEFAULT_GOAL := help

# ---- meta ----
.PHONY: help
help: ## Show this help
	@echo "ESP32-S3-AUDIO-Board — make targets:"
	@grep -E '^[a-zA-Z_ -]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'
	@echo
	@echo "Vars: PORT=$(PORT)  FIRMWARE=$(FIRMWARE)"

.PHONY: activate
activate: ## Print the command to activate the venv in your shell
	@echo "Run this in your shell (make can't change the parent shell):"
	@echo "  source $(VENV)/bin/activate"

# ---- dashboard ----
.PHONY: dashboard dash
dashboard dash: ## Run the Aria server/dashboard (venv python, auto-loads .env) and open the browser
	@echo "Starting dashboard at $(DASH_URL) (Ctrl-C to stop)"
	@( sleep 2 && open $(DASH_URL) ) &
	$(PY) -m server

# ---- firmware / board ----
.PHONY: check-states
check-states: ## Regenerate firmware/states_gen.py from the state contract + syntax-check firmware
	$(PY) scripts/gen_states.py
	$(PY) -m py_compile $(FIRMWARE) $(STATES)
	@echo "states_gen.py regenerated; firmware syntax OK."

.PHONY: deploy redeploy
deploy redeploy: check-states ## Copy firmware (+states_gen.py) -> board and reset
	$(MP) fs cp $(FIRMWARE) :main.py
	$(MP) fs cp $(STATES) :states_gen.py
	$(MP) reset
	@echo "Deployed $(FIRMWARE) + states_gen.py as :main.py/:states_gen.py and reset."
	@echo "Board re-enumerates in ~2-4s."

.PHONY: rollback
rollback: ## Restore $(BACKUP) -> :main.py and reset (undo a bad deploy)
	$(MP) fs cp $(BACKUP) :main.py
	$(MP) reset
	@echo "Rolled back to $(BACKUP) and reset."

.PHONY: reset
reset: ## Soft-reset the board
	$(MP) reset

.PHONY: repl
repl: ## Open a MicroPython REPL on the board (Ctrl-] to exit)
	$(MP) repl

.PHONY: ls
ls: ## List files on the board filesystem
	$(MP) fs ls

.PHONY: run
run: ## Run a script on the board without copying (make run FILE=demo.py)
	$(MP) run $(FILE)

.PHONY: cp
cp: ## Copy a file to the board (make cp FILE=lib/es8311.py DEST=:lib/es8311.py)
	$(MP) fs cp $(FILE) $(DEST)

# ---- self-tests ----
.PHONY: test
test: ## Run the smoke-test safety net (stdlib unittest, no hardware needed)
	$(PY) -m unittest discover -s tests -p 'test_*.py'

.PHONY: test-tools
test-tools: ## Live self-test of the keyless data sources (weather/time/holidays/trains)
	$(PY) -m server.tools.sources

.PHONY: bench
bench: ## Measure the state database (per-turn prompt cost, alert writes, semantic recall)
	$(PY) scripts/bench_store.py
