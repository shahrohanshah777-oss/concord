.DEFAULT_GOAL := help
PHP_TESTS := docker compose -f ops/docker-compose.php-tests.yml
COMPOSE := docker compose --env-file .env -f ops/docker-compose.yml
GITLEAKS_IMAGE := ghcr.io/gitleaks/gitleaks:v8.30.1

# A checkout on a Windows drive (WSL's /mnt/c) may already hold a Windows .venv,
# and small-file IO there is slow. Keep the Linux environment in $HOME instead.
ifneq (,$(filter /mnt/%,$(CURDIR)))
export UV_PROJECT_ENVIRONMENT ?= $(HOME)/.cache/concord/venv
endif

.PHONY: help secrets up up-ai obs demo load down reset logs migrate migration seed drift reconcile test test-integration test-chaos test-property test-php lint lint-php format scan ram

help: ## List the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  %-18s %s\n", $$1, $$2}'

secrets: ## Create .env with random secrets; existing values are kept
	@sh ops/generate-secrets.sh .env.example .env

.env:
	@echo "No .env file yet. Run 'make secrets' first." >&2; exit 1

up: .env ## Build and start the stack, then wait until it is healthy
	$(COMPOSE) up --build --detach --wait

up-ai: .env ## The stack plus the AI layer: the intake worker and a local model in Ollama
	@mkdir -p inbox
	CONCORD_AI=true $(COMPOSE) --profile ai up --build --detach --wait
	$(COMPOSE) exec -T ollama ollama pull $${OLLAMA_MODEL:-qwen2.5:3b}

obs: .env ## Start Prometheus and Grafana: the dashboard is at http://localhost:3000
	$(COMPOSE) --profile observability up --detach --wait prometheus grafana

demo: .env ## Chaos, the ops agent and a document: about 3 minutes once built (ops/demo.sh)
	@sh ops/demo.sh

load: .env ## Measure throughput and sync lag of the running stack; faults=1 adds 10% failures
	uv run --frozen python -m tests.load.run $(if $(faults),--faults)

down: .env ## Stop the stack and keep its data
	$(COMPOSE) --profile ai --profile observability down

reset: .env ## Stop the stack and DELETE its data, keeping the downloaded models
	$(COMPOSE) --profile ai --profile observability down
	docker volume rm --force concord_postgres-data concord_mysql-data concord_wordpress-data concord_prometheus-data

logs: .env ## Follow the logs of every service
	$(COMPOSE) logs --follow

migrate: .env ## Bring the Postgres schema up to date
	uv run --frozen alembic upgrade head

migration: .env ## Draft a migration from schema.py changes: make migration m="add x"
	uv run --frozen alembic revision --autogenerate -m "$(m)"

seed: .env ## Create a few sample deals in the CRM simulator
	$(COMPOSE) exec -T crm-sim python -m simulators.crm_sim.seed

drift: .env ## Edit a few records in the simulators without telling Concord
	$(COMPOSE) exec -T crm-sim python -m simulators.drift

reconcile: .env ## Repair what webhooks missed, with a report in reports/; dry=1 only reports
	@mkdir -p reports
	@$(COMPOSE) exec -T worker concord reconcile $(if $(dry),--dry-run) > reports/latest.md; \
	status=$$?; cat reports/latest.md; \
	$(COMPOSE) exec -T worker concord report --json > reports/latest.json; exit $$status

test: ## Run the tests that need no running services
	uv run --frozen pytest -m "not integration"

test-integration: ## Run the tests that need the stack (make up)
	uv run --frozen pytest -m integration

test-chaos: ## Run the chaos scenarios only; CHAOS_FULL=1 gives them their full durations
	uv run --frozen pytest -m chaos

test-property: ## Run the convergence test only; HYPOTHESIS_PROFILE=nightly runs 300 histories
	uv run --frozen pytest -m property
	@cat reports/convergence-$${HYPOTHESIS_PROFILE:-pr}.json

test-php: ## Run the WordPress plugin's tests, which need Docker only
	$(PHP_TESTS) run --build --rm phpunit; status=$$?; $(PHP_TESTS) down; exit $$status

lint: ## Check lint rules, formatting and types
	uv run --frozen ruff check .
	uv run --frozen ruff format --check .
	uv run --frozen mypy

lint-php: ## Check the plugin against the WordPress Coding Standards
	$(PHP_TESTS) run --build --rm --no-deps phpunit vendor/bin/phpcs

format: ## Fix formatting and auto-fixable lint errors
	uv run --frozen ruff check --fix .
	uv run --frozen ruff format .

scan: ## Scan the whole git history for secrets
	docker run --rm -v "$(CURDIR):/repo:ro" $(GITLEAKS_IMAGE) git /repo --redact --no-banner

ram: .env ## Measure the idle memory use of the running stack
	@sh ops/measure-ram.sh
