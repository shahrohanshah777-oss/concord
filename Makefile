.DEFAULT_GOAL := help
COMPOSE := docker compose --env-file .env -f ops/docker-compose.yml
GITLEAKS_IMAGE := ghcr.io/gitleaks/gitleaks:v8.30.1

# A checkout on a Windows drive (WSL's /mnt/c) may already hold a Windows .venv,
# and small-file IO there is slow. Keep the Linux environment in $HOME instead.
ifneq (,$(filter /mnt/%,$(CURDIR)))
export UV_PROJECT_ENVIRONMENT ?= $(HOME)/.cache/concord/venv
endif

.PHONY: help secrets up down reset logs migrate migration test test-integration lint format scan ram

help: ## List the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  %-18s %s\n", $$1, $$2}'

secrets: ## Create .env with random secrets; existing values are kept
	@sh ops/generate-secrets.sh .env.example .env

.env:
	@echo "No .env file yet. Run 'make secrets' first." >&2; exit 1

up: .env ## Build and start the stack, then wait until it is healthy
	$(COMPOSE) up --build --detach --wait

down: .env ## Stop the stack and keep its data
	$(COMPOSE) down

reset: .env ## Stop the stack and DELETE its data volumes
	$(COMPOSE) down --volumes

logs: .env ## Follow the logs of every service
	$(COMPOSE) logs --follow

migrate: .env ## Bring the Postgres schema up to date
	uv run --frozen alembic upgrade head

migration: .env ## Draft a migration from schema.py changes: make migration m="add x"
	uv run --frozen alembic revision --autogenerate -m "$(m)"

test: ## Run the tests that need no running services
	uv run --frozen pytest -m "not integration"

test-integration: ## Run the tests that need the stack (make up)
	uv run --frozen pytest -m integration

lint: ## Check lint rules, formatting and types
	uv run --frozen ruff check .
	uv run --frozen ruff format --check .
	uv run --frozen mypy

format: ## Fix formatting and auto-fixable lint errors
	uv run --frozen ruff check --fix .
	uv run --frozen ruff format .

scan: ## Scan the whole git history for secrets
	docker run --rm -v "$(CURDIR):/repo:ro" $(GITLEAKS_IMAGE) git /repo --redact --no-banner

ram: .env ## Measure the idle memory use of the running stack
	@sh ops/measure-ram.sh
