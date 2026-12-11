.DEFAULT_GOAL := help
PYTHON ?= python3
VENV ?= .venv
COMPOSE ?= docker compose $(if $(wildcard .env),--env-file .env) -f dev/docker-compose.yml
OBSERVABILITY_PROJECT ?= testpress-observability
OBSERVABILITY_INFRA_REPO ?= git@github.com:testpress/observability-infra.git
OBSERVABILITY_INFRA_REF ?= 5c3492fc13257f015f5fb9328bfd82d81309810e
OBSERVABILITY_INFRA_DIR ?=
OBSERVABILITY_COMPOSE_FILE ?= $(if $(OBSERVABILITY_INFRA_DIR),$(abspath $(OBSERVABILITY_INFRA_DIR))/compose.local.yaml,$(OBSERVABILITY_INFRA_REPO)#$(OBSERVABILITY_INFRA_REF):compose.local.yaml)
OBSERVABILITY_COMPOSE ?= OBSERVABILITY_COMPOSE_FILE="$(OBSERVABILITY_COMPOSE_FILE)" docker compose $(if $(wildcard .env),--env-file .env) -p $(OBSERVABILITY_PROJECT) -f dev/observability-compose.yml
OBSERVABILITY_SERVICES := otel-collector prometheus tempo grafana
TARGET_COMPOSE = $(if $(filter $(SERVICE),$(OBSERVABILITY_SERVICES)),$(OBSERVABILITY_COMPOSE),$(COMPOSE))

.PHONY: help install lint format test pre-commit build check-config check-app-config check-collector-config up core-up core-down rebuild restart down nuke logs ps smoke traffic

help: ## Show development commands
	@awk 'BEGIN {FS = ":.*## "} /^[a-z-]+:.*## / {printf "  %-22s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

install: ## Create a virtualenv and install the SDK with development dependencies
	$(PYTHON) -m venv $(VENV)
	$(VENV)/bin/python -m ensurepip --upgrade
	$(VENV)/bin/python -m pip install -e '.[dev]'

lint: ## Run linter and typechecker (ruff and mypy)
	$(VENV)/bin/ruff check src/ tests/
	$(VENV)/bin/mypy src/

format: ## Format Python source and tests
	$(VENV)/bin/ruff format src/ tests/

pre-commit: ## Run pre-commit hooks on all files
	$(VENV)/bin/pre-commit run --all-files

test: ## Run the SDK test suite (ARGS='-k name' to filter)
	$(VENV)/bin/python -m pytest $(ARGS)

build: ## Build wheel and source distribution
	$(VENV)/bin/python -m build

check-app-config: ## Validate the sample-app Compose configuration offline
	$(COMPOSE) config --quiet

check-config: ## Validate both local Compose configurations
	$(OBSERVABILITY_COMPOSE) config --quiet
	$(COMPOSE) config --quiet

check-collector-config: ## Validate shared Collector YAML with the pinned local image
	$(OBSERVABILITY_COMPOSE) run --rm --no-deps otel-collector validate --config=/etc/otelcol-contrib/config.yaml

core-up: ## Start the shared observability stack (testpress-observability)
	$(OBSERVABILITY_COMPOSE) up --no-build -d --wait --wait-timeout 180

core-down: ## Stop the shared observability stack, preserving data volumes
	$(OBSERVABILITY_COMPOSE) down

up: core-up ## Start the full local stack using existing images (no build)
	$(COMPOSE) up --no-build -d --wait --wait-timeout 180

rebuild: core-up ## Build sample-app image and start the full local stack
	$(COMPOSE) up --build -d --wait --wait-timeout 180

restart: ## Restart without building (SERVICE=sample-app or SERVICE=otel-collector)
ifneq ($(strip $(SERVICE)),)
	$(TARGET_COMPOSE) restart $(SERVICE)
else
	$(OBSERVABILITY_COMPOSE) restart
	$(COMPOSE) restart
endif

down: ## Stop the local stacks, preserving data volumes
	$(COMPOSE) down
	$(OBSERVABILITY_COMPOSE) down

nuke: ## Stop the stacks and delete all data volumes (full reset; data is unrecoverable)
	$(COMPOSE) down --volumes --remove-orphans
	$(OBSERVABILITY_COMPOSE) down --volumes --remove-orphans

logs: ## Follow stack logs (SERVICE=sample-app or SERVICE=otel-collector)
ifneq ($(strip $(SERVICE)),)
	$(TARGET_COMPOSE) logs -f $(SERVICE)
else
	@trap 'kill 0' INT TERM EXIT; $(OBSERVABILITY_COMPOSE) logs -f & $(COMPOSE) logs -f & wait
endif

ps: ## Show stack status
	$(OBSERVABILITY_COMPOSE) ps
	$(COMPOSE) ps

smoke: ## Verify host ingestion, storage, app dependencies, and Grafana
	$(PYTHON) tests/e2e/smoke.py

traffic: ## Generate a bounded sample workload (ARGS overrides the default)
	bash dev/sample-app/generate_traffic.sh $(if $(ARGS),$(ARGS),--count 200 -c 10)
