.PHONY: help setup dev-up dev-down dev-init \
       dev-all dev-all-stub dev-logs dev-status dev-build dev-rebuild \
	test-upload ux-smoke test-fast test test-js test-int test-int-live test-int-stripe test-pipeline-local corpus-check real-acquisition-check blueprint-parity-check verify-local verify-local-api lint fmt check smoke clean prune-branches \
	sast scan scan-iac scan-fs scan-image lint-actions build-rust ci-local

.PHONY: test-pipeline-local-clean test-bootstrap scan-bootstrap

SHELL  := /bin/bash
.DEFAULT_GOAL := help
TOFU ?= tofu

# Resolved once per `make` invocation; empty outside a Docker-outside-of-
# Docker devcontainer, in which case docker-compose.yml/.override.yml fall
# back to "." (see scripts/detect_dood_workspace.sh).
ifeq ($(origin DEV_WORKSPACE),undefined)
DEV_WORKSPACE := $(shell bash scripts/detect_dood_workspace.sh)
endif
export DEV_WORKSPACE

# Default endpoint for host-side script flows. The disposable pipeline target
# selects its own endpoint after establishing its network below.
AZURITE_BLOB_HOST ?= 127.0.0.1
export AZURITE_BLOB_HOST
PIPELINE_COMPOSE_PROJECT := canopex-pipeline-e2e

# ───────────────────── Help ─────────────────────

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-15s\033[0m %s\n", $$1, $$2}'

# ───────────────────── Setup ─────────────────────

setup: ## Install Python deps (Docker required for the app stack — see dev-init/dev-all)
	uv sync --all-extras --inexact

# ───────────────────── Azurite (Docker) ─────────────────────

dev-up: ## Start healthy Azurite and initialize local storage
	bash scripts/dev_stack.sh storage

dev-down: ## Preserve data; stop apps inside the devcontainer, or the whole project on the host
	bash scripts/dev_stack.sh down

dev-init: dev-up ## Start Azurite + create storage containers

# ───────────────────── Full Stack ─────────────────────

dev-all: ## Start the healthy full stack with cached images and real imagery
	bash scripts/dev_stack.sh up

dev-all-stub: ## Full stack, synthetic imagery (CANOPEX_TEST_MODE=1) — fast whole-pipeline regression run, no real Planetary Computer calls
	CANOPEX_TEST_MODE=1 $(MAKE) dev-all

dev-logs: ## Tail logs from all docker-compose services
	bash scripts/dev_stack.sh logs

dev-status: ## Show running, stopped, and initialization service state
	bash scripts/dev_stack.sh status

dev-build: ## Build/cache application images on the host without starting services
	bash scripts/dev_stack.sh build

dev-rebuild: ## Explicitly rebuild application images and wait for healthy services
	bash scripts/dev_stack.sh rebuild

# ───────────────────── Testing ─────────────────────

build-rust: ## Build + install the treesight_rs PyO3 extension into the active venv (needs a Rust toolchain; baked into the dev image)
	uv pip install --force-reinstall ./rust

test-upload: ## Upload sample KML and trigger pipeline
	AZURITE_BLOB_HOST=$(AZURITE_BLOB_HOST) uv run python scripts/simulate_upload.py

ux-smoke: ## UX smoke test across host site, EUDR/conservation/account apps, and the API auth boundary (needs make dev-all running + uv sync --extra ux)
	@uv run python -c "import playwright" 2>/dev/null || { echo "ERROR: playwright not installed. Run: uv sync --extra ux"; exit 1; }
	uv run playwright install chromium --with-deps 2>/dev/null || uv run playwright install chromium
	uv run python scripts/ux_journeys.py

# Freeze and export the raw value only for this target, never through a shell command.
test-fast: override export TESTS := $(value TESTS)
test-fast: ## Run targeted tests for the edit loop (requires TESTS="path-or-node")
	uv run python scripts/run_targeted_tests.py

test-bootstrap: ## Validate bootstrap schema and mocked contracts; no Azure credentials or remote backend
	$(TOFU) -chdir=infra/tofu/bootstrap fmt -check -recursive
	$(TOFU) -chdir=infra/tofu/bootstrap init -backend=false -input=false -lockfile=readonly
	$(TOFU) -chdir=infra/tofu/bootstrap validate -no-color
	$(TOFU) -chdir=infra/tofu/bootstrap test -no-color
	python3 -m unittest discover -s tests -p test_application_contracts.py
	@test ! -f infra/tofu/bootstrap/errored_test.tfstate || { echo "ERROR: bootstrap tests left errored_test.tfstate; inspect it before cleanup." >&2; exit 1; }
	python3 -m scripts.test_foundation_grant_retention --tofu "$(TOFU)"

.PHONY: test-foundation test-foundation-mutations scan-foundation test-retained-infra
test-foundation: ## Validate isolated foundation raw contracts and mock plans; never Azure/backend access
	$(TOFU) -chdir=infra/tofu/foundation fmt -check -recursive
	$(TOFU) -chdir=infra/tofu/foundation init -backend=false -input=false -lockfile=readonly
	$(TOFU) -chdir=infra/tofu/foundation validate -no-color
	@mkdir -p .validation/foundation
	@$(TOFU) -chdir=infra/tofu/foundation test -json -verbose > .validation/foundation/events.jsonl || { cat .validation/foundation/events.jsonl; exit 1; }
	python3 -m scripts.foundation_native_plans .validation/foundation/events.jsonl .validation/foundation/plans
	@test ! -f infra/tofu/foundation/errored_test.tfstate || { echo "ERROR: foundation native test left state; investigate." >&2; exit 1; }

test-retained-infra: ## Prove direct root apply is blocked, using no Azure/backend access
	$(TOFU) -chdir=infra/tofu/modules/cloud_activation_guard fmt -check -recursive
	$(TOFU) -chdir=infra/tofu/modules/cloud_activation_guard init -backend=false -input=false
	$(TOFU) -chdir=infra/tofu/modules/cloud_activation_guard validate -no-color
	$(TOFU) -chdir=infra/tofu/modules/cloud_activation_guard test -no-color
	@set -euo pipefail; \
	if output="$$( $(TOFU) -chdir=infra/tofu/modules/cloud_activation_guard apply -auto-approve -input=false -no-color 2>&1)"; then \
		echo "ERROR: direct root apply was not blocked." >&2; exit 1; \
	fi; \
	grep -Fq "Cloud activation is blocked pending" <<< "$$output" || { printf '%s\n' "$$output" >&2; exit 1; }; \
	printf '%s\n' "$$output"

test-foundation-mutations: test-bootstrap test-foundation ## Prove native gates reject Blob/Cosmos source mutations, offline
	python3 -m scripts.test_foundation_mutations --tofu "$(TOFU)"

test: ## Run unit tests (canonical — CI runs this exact command)
	uv run pytest tests/ -v -m "not integration" --tb=short --cov=. --cov-report=xml

BASE_REF ?= main

coverage-check: ## Enforce changed-lines coverage against origin/BASE_REF (CI and local)
	git config --global --add safe.directory "$${GITHUB_WORKSPACE:-$$(pwd)}"
	git fetch --no-tags origin "+refs/heads/$(BASE_REF):refs/remotes/origin/$(BASE_REF)"
	uv run diff-cover coverage.xml --compare-branch "origin/$(BASE_REF)" --fail-under 80

test-js: ## Execute website/js correctness tests with Node's built-in test runner (no npm deps)
	node --test tests/js/*.test.js

test-int: ## Run integration tests against a running Azurite (creates containers first)
	AZURITE_BLOB_HOST=$(AZURITE_BLOB_HOST) uv run python scripts/init_storage.py
	AZURITE_BLOB_HOST=$(AZURITE_BLOB_HOST) uv run python scripts/run_integration_tests.py --marker integration_azurite tests/test_integration.py

test-int-live: ## Run integration smoke tests against Azurite + local Functions host
	uv run python scripts/run_integration_tests.py --marker integration_live_stack tests/test_pipeline_smoke_e2e.py tests/test_monster_aoi_scale.py

test-int-stripe: ## Run external Stripe integration tests (requires STRIPE_API_KEY)
	uv run python scripts/run_integration_tests.py --marker integration_external tests/test_integration_billing.py

test-pipeline-local-clean: ## Reset the disposable pipeline project, then run the local gate
	rm -f .e2e-local-result.json
	docker compose --file docker-compose.dts-e2e.yml --project-name "$(PIPELINE_COMPOSE_PROJECT)" down --volumes --remove-orphans
	$(MAKE) test-pipeline-local

test-pipeline-local: ## Unattended local/CI pipeline e2e gate with managed Azurite and DTS emulator — no live Azure environment required (#1215)
	rm -f .e2e-local-result.json
	@command -v func >/dev/null 2>&1 || { echo "ERROR: func not found. Run: bash scripts/setup_func_tools.sh"; exit 1; }
	@set -euo pipefail; \
	project=$(PIPELINE_COMPOSE_PROJECT); \
	attached=0; \
	cleanup() { \
		result=$$?; trap - EXIT; \
		if [[ "$$attached" == 1 ]]; then docker network disconnect "$${project}_default" "$$(hostname)" || result=1; fi; \
		docker compose --file docker-compose.dts-e2e.yml --project-name "$$project" down --volumes --remove-orphans || result=1; \
		exit "$$result"; \
	}; \
	trap cleanup EXIT; \
	docker compose --file docker-compose.dts-e2e.yml --project-name "$$project" up -d --wait --wait-timeout 60; \
	if [[ -f /.dockerenv ]]; then \
		docker network connect "$${project}_default" "$$(hostname)"; attached=1; \
		host=azurite; blob_port=10000; queue_port=10001; table_port=10002; \
		scheduler_endpoint=http://durable-task-scheduler:8080; \
	else \
		host=127.0.0.1; \
		blob_port="$$(docker compose --file docker-compose.dts-e2e.yml --project-name "$$project" port azurite 10000 | sed 's/.*://')"; \
		queue_port="$$(docker compose --file docker-compose.dts-e2e.yml --project-name "$$project" port azurite 10001 | sed 's/.*://')"; \
		table_port="$$(docker compose --file docker-compose.dts-e2e.yml --project-name "$$project" port azurite 10002 | sed 's/.*://')"; \
		scheduler_port="$$(docker compose --file docker-compose.dts-e2e.yml --project-name "$$project" port durable-task-scheduler 8080 | sed 's/.*://')"; \
		scheduler_endpoint="http://127.0.0.1:$$scheduler_port"; \
	fi; \
	echo "Using Azurite endpoint $$host and DTS endpoint $$scheduler_endpoint in Compose project $$project"; \
	AZURITE_BLOB_HOST="$$host" AZURITE_BLOB_PORT="$$blob_port" AZURITE_QUEUE_PORT="$$queue_port" AZURITE_TABLE_PORT="$$table_port" uv run python scripts/init_storage.py; \
	AZURITE_BLOB_HOST="$$host" AZURITE_BLOB_PORT="$$blob_port" AZURITE_QUEUE_PORT="$$queue_port" AZURITE_TABLE_PORT="$$table_port" DURABLE_TASK_SCHEDULER_CONNECTION_STRING="Endpoint=$$scheduler_endpoint;TaskHub=DurableFunctionsHub;Authentication=None" uv run python scripts/e2e_local.py; \
	AZURITE_BLOB_HOST="$$host" AZURITE_BLOB_PORT="$$blob_port" AZURITE_QUEUE_PORT="$$queue_port" AZURITE_TABLE_PORT="$$table_port" DURABLE_TASK_SCHEDULER_CONNECTION_STRING="Endpoint=$$scheduler_endpoint;TaskHub=DurableFunctionsHub;Authentication=None" uv run python scripts/dts_emulator_probe.py

real-acquisition-check: ## Run real-world EUDR fixtures against the REAL Planetary Computer provider for manual review (#1379) — not a CI gate
	@command -v func >/dev/null 2>&1 || { echo "ERROR: func not found. Run: bash scripts/setup_func_tools.sh"; exit 1; }
	bash scripts/local_dts_env.sh bash -c 'uv run python scripts/init_storage.py && uv run python scripts/real_acquisition_runner.py'

corpus-check: ## Run the offline AOI corpus against the standard local Azurite and DTS emulators
	@command -v func >/dev/null 2>&1 || { echo "ERROR: func not found. Run: bash scripts/setup_func_tools.sh"; exit 1; }
	bash scripts/local_dts_env.sh bash -c 'uv run python scripts/init_storage.py && uv run python scripts/corpus_runner.py'

blueprint-parity-check: ## Verify fail-closed worker/admission route matrix (needs both local hosts)
	uv run python scripts/validate_blueprint_parity.py

verify-local: ## Full local verification gate: every service/surface/integration in one command (needs make dev-all running) (#1411, surfaces #1414)
	uv run python scripts/verify_local_stack.py

verify-local-api: ## Authenticated API journey with a temporary local OIDC issuer; restores normal auth config (#1557)
	bash scripts/dev_stack.sh api-verifier

lint: ## Static checks: ruff lint + format check + pyright (canonical — CI runs this)
	uv run ruff check .
	uv run ruff format --check .
	uv run pyright

fmt: ## Auto-format and autofix with ruff
	uv run ruff format .
	uv run ruff check --fix .

check: lint test test-js coverage-check ## Full local gate, including CI's coverage gate

ci-local: ## Run the gates inside the dev container image, exactly as CI does (#1086)
	bash scripts/ci_local.sh $(GATE)

# ───────────────────── GitHub Actions linting (actionlint) ─────────────────────
# Single source of truth for actionlint — local (pre-commit) and CI run this
# exact target, so the pinned version and the shellcheck rule suppressions live
# in one place and cannot drift. Mirrors the SEMGREP/TRIVY pattern. See #1080.
#
# actionlint feeds each `run:` script to shellcheck via stdin, so a repo-root
# .shellcheckrc is NOT honoured — the suppressions must be passed via
# SHELLCHECK_OPTS (verified). Keep them here, the only place:
#   SC2129 style-only (individual redirects vs a block); not a bug.
#   SC2016 false positive for our jq programs, which use single quotes so
#          `$var` refers to jq variables, not the shell.
ACTIONLINT_VERSION ?= 1.7.11
ACTIONLINT_DIR := $(HOME)/.cache/actionlint/$(ACTIONLINT_VERSION)
ACTIONLINT_BIN := $(ACTIONLINT_DIR)/actionlint
ACTIONLINT_SHELLCHECK_OPTS ?= -e SC2129 -e SC2016

lint-actions: ## Lint GitHub Actions workflows with pinned actionlint (canonical — CI runs this)
	@command -v shellcheck >/dev/null 2>&1 || { echo "ERROR: shellcheck is required by lint-actions; use the dev image or install it locally." >&2; exit 1; }
	@if [ ! -x "$(ACTIONLINT_BIN)" ]; then \
		echo "Installing actionlint $(ACTIONLINT_VERSION)…"; \
		mkdir -p "$(ACTIONLINT_DIR)"; \
		script="$$(mktemp)"; \
		curl -fsSL "https://raw.githubusercontent.com/rhysd/actionlint/v$(ACTIONLINT_VERSION)/scripts/download-actionlint.bash" -o "$$script"; \
		bash "$$script" "$(ACTIONLINT_VERSION)" "$(ACTIONLINT_DIR)"; \
		rm -f "$$script"; \
	fi
	SHELLCHECK_OPTS="$(ACTIONLINT_SHELLCHECK_OPTS)" "$(ACTIONLINT_BIN)" -color

# ───────────────────── Static analysis (Semgrep) ─────────────────────
# Single source of truth for Semgrep — local and CI run this exact command.
# Pinned version (via uvx) + pinned rule packs (no server-side auto rule
# selection) so results are reproducible and don't drift as the registry
# publishes new rules.
# CI sets SEMGREP_FORMAT=sarif + SEMGREP_OUTPUT=<file> to emit SARIF.
SEMGREP_VERSION ?= 1.163.0
SEMGREP ?= uvx --quiet semgrep@$(SEMGREP_VERSION)
SEMGREP_FORMAT ?= text
SEMGREP_OUTPUT ?=
_SEMGREP_OUT = $(if $(SEMGREP_OUTPUT),--output $(SEMGREP_OUTPUT),)

sast: ## Semgrep static analysis (pinned version + packs — reproducible local == CI)
	$(SEMGREP) scan \
		--config p/python \
		--config p/owasp-top-ten \
		--config p/security-audit \
		--error \
		--exclude tests/ \
		--exclude scripts/ \
		--exclude infra/ \
		--exclude-rule html.security.audit.missing-integrity.missing-integrity \
		$(if $(filter sarif,$(SEMGREP_FORMAT)),--sarif) \
		$(_SEMGREP_OUT)

# ───────────────────── Security scans (Trivy) ─────────────────────
# Single source of truth for Trivy — local, pre-commit, and CI run these.
# The binary version is PINNED for reproducibility + supply-chain safety (we
# never run a brand-new, unvetted release the moment it drops). The vulnerability
# DB is still fetched fresh every run, so CVE detection stays current. Upgrades
# flow through Dependabot (setup-trivy action SHA) with a cooldown window.
# CI installs this exact version via the pinned setup-trivy action; locally,
# scan-* fetches the pinned build into .tools/ if the trivy on PATH differs, so
# local runs match CI ("make updates first, like the pipeline").
# CI sets TRIVY_FORMAT=sarif + TRIVY_OUTPUT=<file> to emit SARIF for Code
# Scanning; the base-image reconcile sets TRIVY_IGNOREFILE= to scan unsuppressed.
TRIVY_VERSION ?= 0.76.2
TRIVY ?= trivy
TRIVY_FORMAT ?= table
TRIVY_OUTPUT ?=
TRIVY_IGNOREFILE ?= .trivyignore
TRIVY_IMAGE_EXIT ?= 1
TRIVY_SCANNERS ?=
TRIVY_SKIP_DIRS ?=
_TRIVY_OUT = $(if $(TRIVY_OUTPUT),--output $(TRIVY_OUTPUT),)
_TRIVY_IGN = $(if $(TRIVY_IGNOREFILE),--ignorefile $(TRIVY_IGNOREFILE),)
_TRIVY_SCAN = $(if $(TRIVY_SCANNERS),--scanners $(TRIVY_SCANNERS),)
_TRIVY_SKIP = $(foreach d,$(TRIVY_SKIP_DIRS),--skip-dirs $(d))

# Resolve a Trivy at exactly $(TRIVY_VERSION); install the pinned build into
# .tools/ when the one on PATH differs. Sets shell var $$T to the binary.
define _trivy
T="$(TRIVY)"; \
if [ "$$($$T --version 2>/dev/null | awk '/Version:/{print $$2; exit}')" != "$(TRIVY_VERSION)" ]; then \
  echo ">> Installing pinned Trivy v$(TRIVY_VERSION) into .tools/ (PATH trivy differs)"; \
  mkdir -p .tools; \
  curl -sfL "https://raw.githubusercontent.com/aquasecurity/trivy/v$(TRIVY_VERSION)/contrib/install.sh" | sh -s -- -b .tools "v$(TRIVY_VERSION)" >/dev/null; \
  T="./.tools/trivy"; \
fi
endef

scan-iac: ## Trivy IaC/config scan (infra/tofu) — advisory
	@$(_trivy); "$$T" config infra/tofu $(_TRIVY_IGN) --severity CRITICAL,HIGH,MEDIUM --exit-code 0 --format $(TRIVY_FORMAT) $(_TRIVY_OUT)

scan-bootstrap: TRIVY_IGNOREFILE = infra/tofu/bootstrap/.trivyignore.yaml
scan-bootstrap: ## Block bootstrap misconfigurations with only scoped, owner-approved exceptions
	@$(_trivy); "$$T" config infra/tofu/bootstrap --tf-vars infra/tofu/bootstrap/tests/scan.tfvars --ignorefile "$(TRIVY_IGNOREFILE)" --severity CRITICAL,HIGH,MEDIUM --exit-code 1 --format $(TRIVY_FORMAT) $(_TRIVY_OUT)
	@$(_trivy); for phase in namespace custody encryption cosmos-encryption; do \
		echo "Scanning application governance phase: $$phase"; \
		"$$T" config infra/tofu/bootstrap --tf-vars "tests/fixtures/application_governance/scan-$$phase.tfvars.json" --ignorefile "$(TRIVY_IGNOREFILE)" --severity CRITICAL,HIGH,MEDIUM --exit-code 1 --format $(TRIVY_FORMAT) $(if $(TRIVY_OUTPUT),--output "$(TRIVY_OUTPUT).$$phase",) || exit $$?; \
	done

scan-foundation: test-foundation ## Scan all actual phase plans with only two scoped owner-approved by-design exceptions
	python3 -m scripts.foundation_scan_policy
	@$(_trivy); "$$T" config .validation/foundation/plans --misconfig-scanners terraformplan-json --ignorefile infra/tofu/foundation/.trivyignore.yaml --severity CRITICAL,HIGH,MEDIUM --exit-code 1 --format $(TRIVY_FORMAT) $(_TRIVY_OUT) && python3 -m scripts.test_foundation_scan_policy --trivy "$$T"

scan-fs: ## Trivy filesystem scan (deps + Dockerfiles, vulns only) — blocks on fixable CRITICAL/HIGH
	@$(_trivy); "$$T" fs . $(_TRIVY_IGN) --scanners vuln --severity CRITICAL,HIGH --ignore-unfixed --exit-code 1 --format $(TRIVY_FORMAT) $(_TRIVY_OUT)

scan-image: ## Trivy image scan (set IMAGE=...; TRIVY_IMAGE_EXIT=0 for advisory; TRIVY_SKIP_DIRS="a b" to exclude bundled tool dirs) — blocks on fixable CRITICAL/HIGH
	@$(_trivy); "$$T" image $(IMAGE) $(_TRIVY_IGN) $(_TRIVY_SCAN) $(_TRIVY_SKIP) --severity CRITICAL,HIGH --ignore-unfixed --exit-code $(TRIVY_IMAGE_EXIT) --format $(TRIVY_FORMAT) $(_TRIVY_OUT)

scan: scan-iac scan-fs ## Run repo Trivy scans (IaC + filesystem)

smoke: ## GET admission /api/health/deep and exit non-zero if not healthy
	@FUNC_URL=$${FUNC_URL:-http://localhost:7072}; \
	echo "Smoke-checking $${FUNC_URL}/api/health/deep …"; \
	RESPONSE=$$(curl -sf "$${FUNC_URL}/api/health/deep" 2>/dev/null); \
	if [ -z "$$RESPONSE" ]; then echo "ERROR: /api/health/deep unreachable" >&2; exit 1; fi; \
	STATUS=$$(echo "$$RESPONSE" | python3 -c "import sys,json; print(json.load(sys.stdin).get('status','unknown'))"); \
	echo "Health status: $${STATUS}"; \
	if [ "$$STATUS" = "failing" ]; then echo "FAILED: health/deep reports failing" >&2; exit 1; fi; \
	echo "OK"

# ───────────────────── Cleanup ─────────────────────

clean: ## Reset this project's data and models (requires DEV_RESET_DATA=1, host only)
	bash scripts/dev_stack.sh clean

prune-branches: ## Delete local branches whose upstream was deleted (merged/closed PRs)
	@git fetch --prune
	@gone=$$(git for-each-ref --format='%(refname:short) %(upstream:track)' refs/heads \
		| awk '$$2=="[gone]"{print $$1}'); \
	if [ -z "$$gone" ]; then \
		echo "No stale branches to prune."; \
	else \
		echo "$$gone" | xargs -r git branch -D; \
	fi
