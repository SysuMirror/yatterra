# Yatterra common workflows. Override ROOT/config via environment if needed.
SHELL := /usr/bin/env bash
ROOT ?= $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
PYTHON ?= /usr/bin/python3
FRONTEND := $(ROOT)/web/frontend

.PHONY: help test frontend-typecheck frontend-test spa-stage deploy-install \
        deploy-activate deploy-rollback deploy-status backup-now control-db-provision

help:
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | sed 's/:.*## / — /'

test: ## Run backend unittest suite
	cd $(ROOT) && PYTHONDONTWRITEBYTECODE=1 $(PYTHON) -B -m unittest discover -s web/tests -q

frontend-typecheck: ## Type-check SPA
	cd $(FRONTEND) && npx tsc --noEmit

frontend-test: ## Run frontend unit tests (if configured)
	cd $(FRONTEND) && npm test

spa-stage: ## Build SPA into staging (prints release path)
	cd $(FRONTEND) && $(PYTHON) scripts/publish_spa.py build

deploy-install: ## Render and install systemd units/router config
	sudo $(PYTHON) $(ROOT)/scripts/deploy_roles.py install

deploy-activate: ## Switch from legacy web to role topology
	sudo $(PYTHON) $(ROOT)/scripts/deploy_roles.py activate

deploy-rollback: ## Roll back to legacy yatterra-web
	sudo $(PYTHON) $(ROOT)/scripts/deploy_roles.py rollback

deploy-status: ## Show active role units
	$(PYTHON) $(ROOT)/scripts/deploy_roles.py status

reload: ## Readiness-gated hot reload of the api role (no dropped requests)
	sudo $(PYTHON) $(ROOT)/scripts/deploy_roles.py reload

update: ## Self-update: pin a revision, build SPA, migrate, gated reload (ARGS="--rev x")
	sudo $(PYTHON) $(ROOT)/scripts/self_update.py $(ARGS)

deploy-adopt: ## Create the deploy checkout and point WEB_DIR at it (once)
	sudo $(PYTHON) $(ROOT)/scripts/adopt_deploy_dir.py $(ARGS)

backup-now: ## Snapshot platform state
	sudo $(PYTHON) $(ROOT)/scripts/backup_state.py

control-db-provision: ## Create control DB if needed and apply migrations
	sudo $(PYTHON) $(ROOT)/scripts/provision_control_db.py
