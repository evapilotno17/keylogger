# =============================================================================
#  keylogarithm Makefile — user-facing convenience wrapper
#  -----------------------------------------------------------------------------
#  Self-contained design: everything except the LaunchAgent plists lives
#  inside the project tree. Binary runs from <project>/build/, dashboard
#  runs straight from <project>/dashboard.py, data lives at <project>/data/,
#  logs at <project>/logs/.
#
#  All shell expansions of path variables are double-quoted to survive
#  paths with spaces, parens, etc. (the repo lives in `keylogarithm (1)/`
#  on this machine, which the shell will gleefully misinterpret unquoted).
#
#  Daily flow:
#      make build       # after editing the C++ code
#      make install     # one-time per machine: writes plists, makes dirs
#      make start       # boots both agents into launchd
#      make permissions # grant TCC if first run or binary moved
#      make open        # opens the dashboard in your browser
#      make stop        # tears the agents down
#      make logs        # tails the daemon + dashboard log files
#      make dev         # run both in foreground (no launchd) — for hacking
#
#  Author: Claude Opus 4.7 · kyuubaude 🦊 (commissioned by Ani)
# =============================================================================

# ----- knobs you can override on the command line ---------------------------
PYTHON        ?= /usr/bin/python3
BUILD_DIR     ?= build
BUILD_TYPE    ?= RelWithDebInfo
DASHBOARD_URL ?= http://127.0.0.1:9876

# ----- derived paths (everything anchored to the project root) -------------
PROJECT_DIR     := $(CURDIR)
HOME_DIR        := $(shell echo $$HOME)
USER_ID         := $(shell id -u)
LAUNCH_AGENTS   := $(HOME_DIR)/Library/LaunchAgents

# Runtime state — all inside the project tree (gitignored)
STATE_DIR       := $(PROJECT_DIR)/data
LOG_DIR         := $(PROJECT_DIR)/logs

# Where the binary and dashboard live (no install copy needed)
LOGGER_BIN      := $(PROJECT_DIR)/$(BUILD_DIR)/plerooma-logger
DASHBOARD_SCRIPT:= $(PROJECT_DIR)/dashboard.py

# Plist sources + destinations (macOS forces ~/Library/LaunchAgents/)
LOGGER_PLIST_IN    := com.plerooma.logger.plist.in
DASHBOARD_PLIST_IN := com.plerooma.dashboard.plist.in
LOGGER_PLIST       := $(LAUNCH_AGENTS)/com.plerooma.logger.plist
DASHBOARD_PLIST    := $(LAUNCH_AGENTS)/com.plerooma.dashboard.plist

LOGGER_LABEL    := gui/$(USER_ID)/com.plerooma.logger
DASHBOARD_LABEL := gui/$(USER_ID)/com.plerooma.dashboard

# ----- pretty output --------------------------------------------------------
C_RESET  := \033[0m
C_DIM    := \033[2m
C_BOLD   := \033[1m
C_FOX    := \033[38;5;215m

define say
	@printf "$(C_FOX)▸$(C_RESET) $(C_BOLD)%s$(C_RESET) %s\n" "$(1)" "$(2)"
endef

# ============================================================================
#  Default
# ============================================================================
.DEFAULT_GOAL := help

.PHONY: help
help:  ## Show this help
	@printf "$(C_FOX)keylogarithm$(C_RESET)  $(C_DIM)— pLerOOMa keylogger 🦊$(C_RESET)\n\n"
	@printf "$(C_BOLD)Targets:$(C_RESET)\n"
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z_-]+:.*?##/ { printf "  $(C_FOX)%-18s$(C_RESET) %s\n", $$1, $$2 }' $(MAKEFILE_LIST)
	@printf "\n$(C_BOLD)Paths:$(C_RESET)\n"
	@printf "  $(C_DIM)binary    $(C_RESET) %s\n" "$(LOGGER_BIN)"
	@printf "  $(C_DIM)dashboard $(C_RESET) %s\n" "$(DASHBOARD_SCRIPT)"
	@printf "  $(C_DIM)state     $(C_RESET) %s\n" "$(STATE_DIR)"
	@printf "  $(C_DIM)logs      $(C_RESET) %s\n" "$(LOG_DIR)"
	@printf "  $(C_DIM)plists    $(C_RESET) %s\n" "$(LAUNCH_AGENTS)"
	@printf "  $(C_DIM)ui        $(C_RESET) %s\n" "$(DASHBOARD_URL)"

# ============================================================================
#  Build
# ============================================================================
.PHONY: build
build:  ## Configure + compile the C++ daemon
	$(call say,build,configuring + compiling)
	@cmake -S . -B "$(BUILD_DIR)" -DCMAKE_BUILD_TYPE=$(BUILD_TYPE)
	@cmake --build "$(BUILD_DIR)" -j

.PHONY: clean
clean:  ## Remove the build directory
	$(call say,clean,removing $(BUILD_DIR))
	@rm -rf "$(BUILD_DIR)"

# ============================================================================
#  Install / uninstall — just the LaunchAgent plists (everything else stays
#  in the project tree).
# ============================================================================
.PHONY: install
install: build  ## Generate LaunchAgent plists + create data/logs dirs
	$(call say,install,creating directories)
	@mkdir -p "$(LAUNCH_AGENTS)" "$(STATE_DIR)" "$(LOG_DIR)"

	$(call say,install,daemon plist → $(LOGGER_PLIST))
	@sed -e "s|@PLEROOMA_PROJECT@|$(PROJECT_DIR)|g" \
	     "$(LOGGER_PLIST_IN)" > "$(LOGGER_PLIST)"

	$(call say,install,dashboard plist → $(DASHBOARD_PLIST))
	@sed -e "s|@PLEROOMA_PROJECT@|$(PROJECT_DIR)|g" \
	     "$(DASHBOARD_PLIST_IN)" > "$(DASHBOARD_PLIST)"

	$(call say,install,done — next: $(C_FOX)make start$(C_RESET))

.PHONY: uninstall
uninstall: stop  ## Remove LaunchAgent plists (keeps data + logs)
	$(call say,uninstall,removing plists)
	@rm -f "$(LOGGER_PLIST)" "$(DASHBOARD_PLIST)"
	$(call say,uninstall,done — data + logs left intact)

# ============================================================================
#  Lifecycle (launchd)
# ============================================================================

.PHONY: _check-installed
_check-installed:
	@if [ ! -f "$(LOGGER_PLIST)" ] || [ ! -f "$(DASHBOARD_PLIST)" ]; then \
	    printf "$(C_FOX)!$(C_RESET) plists missing in $(LAUNCH_AGENTS)/\n"; \
	    printf "  run $(C_BOLD)make install$(C_RESET) first.\n"; \
	    exit 1; \
	fi
	@if [ ! -f "$(LOGGER_BIN)" ]; then \
	    printf "$(C_FOX)!$(C_RESET) binary missing at $(LOGGER_BIN)\n"; \
	    printf "  run $(C_BOLD)make build$(C_RESET) first.\n"; \
	    exit 1; \
	fi

.PHONY: start
start: _check-installed  ## Bootstrap both LaunchAgents (daemon + dashboard)
	@$(MAKE) --no-print-directory start-daemon
	@$(MAKE) --no-print-directory start-dashboard
	$(call say,start,done — run $(C_FOX)make open$(C_RESET) to launch the UI)

.PHONY: start-daemon
start-daemon: _check-installed  ## Bootstrap (or kickstart if already loaded) the daemon
	$(call say,start-daemon,launchctl)
	@if launchctl print $(LOGGER_LABEL) >/dev/null 2>&1; then \
	    launchctl kickstart $(LOGGER_LABEL); \
	else \
	    launchctl bootstrap gui/$(USER_ID) "$(LOGGER_PLIST)"; \
	fi

.PHONY: start-dashboard
start-dashboard: _check-installed  ## Bootstrap (or kickstart if already loaded) the dashboard
	$(call say,start-dashboard,launchctl)
	@if launchctl print $(DASHBOARD_LABEL) >/dev/null 2>&1; then \
	    launchctl kickstart $(DASHBOARD_LABEL); \
	else \
	    launchctl bootstrap gui/$(USER_ID) "$(DASHBOARD_PLIST)"; \
	fi

.PHONY: stop
stop:  ## Tear down both LaunchAgents
	@$(MAKE) --no-print-directory stop-daemon
	@$(MAKE) --no-print-directory stop-dashboard

.PHONY: stop-daemon
stop-daemon:  ## Tear down just the daemon
	$(call say,stop-daemon,launchctl bootout)
	-@launchctl bootout $(LOGGER_LABEL) 2>/dev/null || true

.PHONY: stop-dashboard
stop-dashboard:  ## Tear down just the dashboard
	$(call say,stop-dashboard,launchctl bootout)
	-@launchctl bootout $(DASHBOARD_LABEL) 2>/dev/null || true

.PHONY: restart
restart:  ## Kickstart both LaunchAgents (faster than stop + start)
	@$(MAKE) --no-print-directory restart-daemon
	@$(MAKE) --no-print-directory restart-dashboard

.PHONY: restart-daemon
restart-daemon:  ## Kickstart just the daemon
	$(call say,restart-daemon,launchctl kickstart -k)
	-@launchctl kickstart -k $(LOGGER_LABEL)

.PHONY: restart-dashboard
restart-dashboard:  ## Kickstart just the dashboard (pick up dashboard.py edits)
	$(call say,restart-dashboard,launchctl kickstart -k)
	-@launchctl kickstart -k $(DASHBOARD_LABEL)

.PHONY: status
status:  ## Show launchctl status of both agents
	@printf "$(C_BOLD)daemon$(C_RESET)    "
	-@launchctl print $(LOGGER_LABEL) 2>/dev/null | grep -E 'state|pid' | head -2 || echo "  (not loaded)"
	@printf "$(C_BOLD)dashboard$(C_RESET) "
	-@launchctl print $(DASHBOARD_LABEL) 2>/dev/null | grep -E 'state|pid' | head -2 || echo "  (not loaded)"

# ============================================================================
#  Day-to-day
# ============================================================================
.PHONY: open
open:  ## Open the dashboard in your default browser
	@open $(DASHBOARD_URL)

.PHONY: permissions
permissions:  ## Open Finder + Accessibility pane so you can drag in the binary
	@if [ ! -f "$(LOGGER_BIN)" ]; then \
	    printf "$(C_FOX)!$(C_RESET) binary not built yet — run $(C_BOLD)make build$(C_RESET) first\n"; \
	    exit 1; \
	fi
	$(call say,permissions,opening Finder at $(BUILD_DIR)/)
	@open "$(PROJECT_DIR)/$(BUILD_DIR)"
	@sleep 0.4
	$(call say,permissions,opening Accessibility settings)
	@open "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
	@printf "\n  $(C_BOLD)Step 1 — Accessibility$(C_RESET) (System Settings is now open here):\n"
	@printf "    • drag $(C_FOX)plerooma-logger$(C_RESET) from Finder onto the list\n"
	@printf "    • toggle its switch $(C_BOLD)on$(C_RESET)\n\n"
	@printf "  $(C_BOLD)Step 2 — Input Monitoring$(C_RESET) (next pane):\n"
	@printf "    • run $(C_FOX)make permissions-input$(C_RESET) to jump there\n"
	@printf "    • repeat: drag the binary in, toggle on\n\n"
	@printf "  $(C_BOLD)Step 3 — pick up the new TCC verdict$(C_RESET):\n"
	@printf "    • $(C_FOX)make restart-daemon$(C_RESET)\n"
	@printf "    • type anywhere; dashboard should light up within ~2 seconds\n\n"

.PHONY: permissions-input
permissions-input:  ## Jump to the Input Monitoring pane (step 2 of permissions)
	$(call say,permissions-input,opening Input Monitoring settings)
	@open "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent"
	@printf "\n  drag $(C_FOX)plerooma-logger$(C_RESET) from Finder onto the list, toggle on,\n"
	@printf "  then run $(C_FOX)make restart-daemon$(C_RESET).\n\n"

.PHONY: logs
logs:  ## Tail both log files (Ctrl-C to exit)
	$(call say,logs,$(LOG_DIR))
	@mkdir -p "$(LOG_DIR)"
	@touch "$(LOG_DIR)/logger.err.log" "$(LOG_DIR)/logger.out.log" \
	       "$(LOG_DIR)/dashboard.err.log" "$(LOG_DIR)/dashboard.out.log"
	@tail -F "$(LOG_DIR)/logger.err.log" "$(LOG_DIR)/dashboard.err.log"

.PHONY: db
db:  ## Open an interactive sqlite3 shell on the events DB
	@sqlite3 "$(STATE_DIR)/keylogger.db"

.PHONY: count
count:  ## Quick row count from the events table
	@sqlite3 "$(STATE_DIR)/keylogger.db" "SELECT COUNT(*) || ' events' FROM events;"

.PHONY: extract
extract:  ## Write today's typing to data/corpus/YYYY-MM-DD.txt (or DATE=YYYY-MM-DD)
	@$(PYTHON) "$(DASHBOARD_SCRIPT)" --extract $(if $(DATE),$(DATE),today)

.PHONY: extract-yesterday
extract-yesterday:  ## Write yesterday's typing to data/corpus/
	@$(PYTHON) "$(DASHBOARD_SCRIPT)" --extract yesterday

.PHONY: extract-all
extract-all:  ## Write every day with data to data/corpus/ (one .txt per day)
	@$(PYTHON) "$(DASHBOARD_SCRIPT)" --extract all

.PHONY: backup
backup:  ## Snapshot the SQLite DB safely (uses sqlite .backup, not cp)
	@mkdir -p "$(STATE_DIR)/backups"
	@TS=$$(date +%Y%m%d-%H%M%S); \
	 sqlite3 "$(STATE_DIR)/keylogger.db" ".backup \"$(STATE_DIR)/backups/keylogger-$$TS.db\""; \
	 printf "$(C_FOX)▸$(C_RESET) $(C_BOLD)backup$(C_RESET) saved → %s\n" "$(STATE_DIR)/backups/keylogger-$$TS.db"

# ============================================================================
#  Development — run in foreground, no launchd
# ============================================================================
.PHONY: dev
dev: build  ## Run daemon (foreground) + dashboard (background) for hacking
	@mkdir -p "$(STATE_DIR)" "$(LOG_DIR)"
	$(call say,dev,starting dashboard in background)
	@$(PYTHON) "$(DASHBOARD_SCRIPT)" & echo $$! > "$(BUILD_DIR)/.dashboard.pid"
	@trap 'kill `cat "$(BUILD_DIR)/.dashboard.pid"` 2>/dev/null; rm -f "$(BUILD_DIR)/.dashboard.pid"' EXIT INT TERM; \
	 "$(LOGGER_BIN)"

.PHONY: dev-dashboard
dev-dashboard:  ## Run only the dashboard in the foreground
	@$(PYTHON) "$(DASHBOARD_SCRIPT)"
