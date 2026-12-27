.PHONY: format
format:
	uv run ruff format

.PHONY: lint
lint:
	uv run ruff check

.PHONY: lint_fix
lint_fix:
	uv run ruff check --fix

.PHONY: mypy
mypy:
	uv run --locked --extra ui mypy \
		--config-file pyproject.toml \
		--package composeui_hpc \
		--package tests \
		--package examples \
		--show-traceback
	uv run --locked --extra ui mypy --config-file pyproject.toml specs --show-traceback
	# the calls of Windows, which mypy skips on another platform
	uv run --locked --extra ui mypy --config-file pyproject.toml --platform win32 \
		--follow-imports=silent src/composeui_hpc/runner/windows

# pyright, pyrefly and ty check the tests (`[tool.pyright]`, `[tool.pyrefly]` and `[tool.ty]` in
# pyproject.toml); pyright also checks the package's __init__.py
.PHONY: pyright
pyright:
	uv run --locked --extra ui pyright

.PHONY: pyrefly
pyrefly:
	uv run --locked --extra ui pyrefly check

.PHONY: ty
ty:
	uv run --locked --extra ui ty check

.PHONY: check
check: format lint_fix mypy pyright pyrefly ty

# everystate, a TLA+ model checker without Java: it checks each design of specs/ (Name.tla, with
# its properties in Name.cfg) in every state it can reach, then runs of the real code
# (specs/check_specs.py). Downloaded once into specs/vendor/, not committed. On Linux only, as
# run.sh: the runs start it
EVERYSTATE_VERSION := 0.4.2
EVERYSTATE_PLATFORM := $(if $(filter aarch64 arm64,$(shell uname -m)),linux-arm64,linux-x64)
EVERYSTATE_DIR := specs/vendor/everystate-$(EVERYSTATE_VERSION)-$(EVERYSTATE_PLATFORM)
EVERYSTATE := $(EVERYSTATE_DIR)/everystate
# the SHA-256 of each release archive (github.com/mattzcarey/everystate): change them with the
# version
EVERYSTATE_SHA256_linux-x64 := 3235228424c786aff28896a7c96f3ffb3656394f67a0a0b563d59b0a5a0570a5
EVERYSTATE_SHA256_linux-arm64 := f8b6caf3cf54a403d28b736fadc0c37669d2d464cdce6c264700e53ce0c823ca
EVERYSTATE_SHA256 := $(EVERYSTATE_SHA256_$(EVERYSTATE_PLATFORM))

$(EVERYSTATE):
	mkdir -p $(EVERYSTATE_DIR)
	curl -sSfL -o $(EVERYSTATE_DIR).tar.gz https://github.com/mattzcarey/everystate/releases/download/v$(EVERYSTATE_VERSION)/everystate-$(EVERYSTATE_PLATFORM).tar.gz
	echo "$(EVERYSTATE_SHA256)  $(EVERYSTATE_DIR).tar.gz" | sha256sum -c
	tar -xzf $(EVERYSTATE_DIR).tar.gz -C $(EVERYSTATE_DIR)
	# the archive's binary has no execute bit
	chmod +x $@

# the archive kept beside it is checked again on each run, such as one from CI's cache
.PHONY: specs
specs: $(EVERYSTATE)
	@echo "$(EVERYSTATE_SHA256)  $(EVERYSTATE_DIR).tar.gz" | sha256sum -c \
		|| { echo "Delete specs/vendor/ to download it again"; exit 1; }
	uv run --locked --extra ui python specs/check_specs.py everystate $(EVERYSTATE)

# git's hooks of .githooks/ in this clone: a commit's branch and message follow AGENTS.md
.PHONY: hooks
hooks:
	git config core.hooksPath .githooks

# the test workers (pytest-xdist): a number, such as `make test PYTEST_WORKERS=8` on a machine
# that runs out of memory with a worker per CPU
PYTEST_WORKERS ?= auto

# the documentation site (Sphinx + MyST): the guides and the API reference, in docs/_build/html;
# any warning fails it. The app layer's pages need the `ui` extra
.PHONY: docs
docs:
	uv run --group docs --extra ui sphinx-build -W --keep-going -b html docs docs/_build/html

# the screenshots of the views, on Qt, Textual and the web, into docs/images/; needs the
# screenshots group's Chromium (`uv run --group screenshots playwright install chromium`).
# Pass names to take only some of them: make screenshots SCENES="runs machines". mypy checks
# the script first: `make mypy` doesn't, as it would need this group and every
# extra in each CI job
.PHONY: screenshots
screenshots:
	uv run --locked --all-extras --group screenshots mypy --config-file pyproject.toml \
		docs/screenshots.py
	QT_QPA_PLATFORM=offscreen uv run --all-extras --group screenshots python docs/screenshots.py $(SCENES)

.PHONY: test
# in parallel, a worker per CPU by default, with coverage of src/
test:
	uv run pytest tests -n $(PYTEST_WORKERS) --cov=src --cov-report=term-missing:skip-covered
