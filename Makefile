# Run make check before pushing; individual targets support focused checks.
# Defaults to .venv; CI passes VENV= to use the tools on PATH.

VENV ?= .venv/bin/
PYTHON ?= $(VENV)python
LINT_IMPORTS ?= $(VENV)lint-imports
SKYLOS ?= $(VENV)skylos
RUFF ?= $(VENV)ruff

# Diff base for quality and comments-diff; CI passes the push's base.
BASE ?= origin/main
SCA_DIR ?= /tmp/stormpulse-sca

GARAGE_COMPOSE = docker compose -f docker/garage.test.yml

.PHONY: check gates gates-clone format test mypy fitness deadcode security quality pre-release-check release-smoke clean \
        wire-contract log-line-contract garage-up garage-down test-wire test-garage-wire \
        test-ci

# Umbrella: every check in one command. No Docker, no network (except
# `security`, whose AI-defect checks may consult the PyPI registry).
check: format quality comments-diff security test mypy fitness deadcode

# What CI runs, under the name the build workflow asks for, on the uncommitted tree.
gates: format gates-clone security test mypy fitness deadcode

# Clone targets read only commits, so a throwaway clone commits the tree.
CLONE_TARGETS := quality comments-diff
# $(abspath) needs a VENV path: under VENV= it breaks, and CI never calls this.
gates-clone:
	@set -e; T=$$(mktemp -d); trap 'rm -rf "$$T"' EXIT; \
	B=$$(git rev-parse --verify "$(BASE)^{commit}"); \
	git clone -q --local --no-hardlinks . "$$T/r"; \
	git diff --binary HEAD | git -C "$$T/r" apply --allow-empty --whitespace=nowarn; \
	git ls-files -o --exclude-standard -z | tar --null -T - -cf - | tar -xf - -C "$$T/r"; \
	git -C "$$T/r" add -A; \
	git -C "$$T/r" -c user.name=gates -c user.email=gates@localhost commit -qm gates --allow-empty; \
	$(MAKE) --no-print-directory -C "$$T/r" $(CLONE_TARGETS) BASE=$$B \
		SKYLOS=$(abspath $(SKYLOS)) PYTHON=$(abspath $(PYTHON))

# Check unused functions, imports, variables, classes, and files (SKY-U001..U005).
# Exclude parameters: callbacks must preserve interface signatures.
# Explain deliberate exceptions with inline skylos: ignore[...] comments.
deadcode:
	$(SKYLOS) . --select SKY-U001,SKY-U002,SKY-U003,SKY-U004,SKY-U005 --format concise

# Security, secrets, and AI-defect gate; pyproject.toml sets zero tolerance and exclusions.
# SCA reads exact pins only, so it scans the installed tree frozen to pins,
# minus the installer's own packages, as pip freeze does.
security:
	$(SKYLOS) . --danger --secrets --ai-defects --gate --format concise
	rm -rf $(SCA_DIR) && mkdir -p $(SCA_DIR)/resolved
	$(PYTHON) -c 'import importlib.metadata as m; print("\n".join(sorted({f"{d.name}=={d.version}" for d in m.distributions() if d.name not in {"pip", "setuptools", "wheel"}})))' > $(SCA_DIR)/resolved/requirements.txt
	$(SKYLOS) $(SCA_DIR) --sca --gate --format concise

# Check committed changes ahead of $(BASE); uncommitted edits are excluded.
# Skip empty diffs because Skylos would scan the entire legacy baseline.
# SKY-L009 (print) is ignored globally for CLI output and wizards.
quality:
	@if [ -z "$$(git diff --name-only $(BASE)...HEAD)" ]; then \
		echo "quality: no commits ahead of $(BASE), skipping"; \
	else \
		$(SKYLOS) . --quality --diff $(BASE) --gate --format concise; \
	fi

test:
	$(PYTHON) -m pytest -q

# CI's test job as CI runs it: its image, as root, on a read-only copy of this tree.
# Catches what a .venv run cannot (root-only failures); needs Docker, so not in check.
CI_IMAGE ?= $(shell grep -om1 'image: [^ ]*' .forgejo/workflows/test.yml | cut -d' ' -f2)
test-ci:
	docker run --rm -v "$(CURDIR)":/src:ro $(CI_IMAGE) bash -c 'mkdir /w && \
	  tar -C /src --exclude=.venv --exclude=.git --exclude=__pycache__ -cf - . | tar -xf - -C /w && \
	  cd /w && pip install -q -e ".[dev]" >/dev/null && make VENV= test'

# Wire tests use real containers under tests/wire/ and are excluded from make check.
# Each integration supplies <name>-up and test-<name>-wire targets.

# Every integration's wire tests. Needs every integration's container up.
test-wire:
	$(PYTHON) -m pytest -m wire -q

# Garage tests provision their own key and bucket; a missing container fails.
# Test candidate builds with:
# GARAGE_IMAGE=dxflrs/garage:v2.4.0 make garage-up && make test-garage-wire

garage-up:
	$(GARAGE_COMPOSE) up -d

garage-down:
	$(GARAGE_COMPOSE) down

test-garage-wire:
	$(PYTHON) -m pytest -m "wire and garage" -q

mypy:
	$(PYTHON) -m mypy .

# First, so every later gate reads the bytes the pre-commit hook will commit.
format:
	$(RUFF) check .
	$(RUFF) format --check .

# CORE-001: import-linter checks topology; fitness/ runs the remaining checks.
# See _architecture/adrs/core/001-fitness-functions.md.
fitness:
	$(LINT_IMPORTS)
	$(PYTHON) -m fitness

# CORE-008: regenerate after changing Integration dataclasses or command params; review and commit.
# Exits 1 when the artifact changes; fitness rejects stale contracts.
wire-contract:
	$(PYTHON) -m scripts.generate_wire_contract

# Publish log fields separately from the runtime wire-contract.json digest,
# so logging changes cannot block destructive reconciliation. Review the diff.
log-line-contract:
	$(PYTHON) -m scripts.generate_log_line_contract

# CORE-002 release-time check. Asserts pyproject [project].version matches
# the top CHANGELOG.md entry. Run before `uv publish`.
pre-release-check:
	$(PYTHON) scripts/pre_release_check.py

# CORE-002 step 4's smoke test, as a target: the committed tree's wheel installs in
# a fresh venv and reports [project].version. Built outside the checkout, so no build/.
release-smoke:
	@set -e; T=$$(mktemp -d); trap 'rm -rf "$$T"' EXIT; mkdir "$$T/src"; \
	git archive HEAD | tar -x -C "$$T/src"; \
	uv build --wheel --out-dir "$$T/dist" "$$T/src" >/dev/null; \
	python3 -m venv "$$T/venv"; "$$T/venv/bin/pip" install -q --disable-pip-version-check "$$T"/dist/*.whl; \
	want="storm-pulse-agent v$$($(PYTHON) -c 'import tomllib; print(tomllib.load(open("'"$$T"'/src/pyproject.toml", "rb"))["project"]["version"])')"; \
	got="$$("$$T/venv/bin/stormpulse" --version)"; \
	[ "$$got" = "$$want" ] || { echo "release-smoke: the wheel says '$$got', pyproject says '$$want'"; exit 1; }; \
	echo "release-smoke: ok, the wheel installs and reports $$want"

clean:
	rm -rf .mypy_cache .pytest_cache .import_linter_cache dist/ build/
	find . -type d -name __pycache__ -prune -exec rm -rf {} +

# Comment inventory is advisory; staged/committed gates reject changed oversized blocks.
.PHONY: comments comments-staged comments-diff
comments:
	$(PYTHON) scripts/comment_blocks.py --all

comments-staged:
	$(PYTHON) scripts/comment_blocks.py --staged

comments-diff:
	$(PYTHON) scripts/comment_blocks.py --diff $(BASE)
