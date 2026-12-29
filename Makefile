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
# any warning fails it. The app layer's pages need the `ui` extra. The site is built whole each time:
# the sitemap lists only the pages of this build, and the page of a deleted file would stay
.PHONY: docs
docs:
	rm -rf docs/_build/html
	COMPOSEUI_HPC_DOCS_LATEST_TAG=$(LATEST_TAG) uv run --group docs --extra ui \
		sphinx-build -W --keep-going -b html docs docs/_build/html

# the latest release, such as v0.2.0: not a pre-release, such as v0.3.0rc1
LATEST_TAG = $(shell git tag --list 'v*' --sort=-version:refname \
	| grep -Ex 'v[0-9]+\.[0-9]+\.[0-9]+' | head -n 1)
RELEASE_DIR := docs/_build/release

# the pages of the latest release, under stable/ of the site that `make docs` built. They are the
# release's own, with its code, and today's look: conf.py, the templates and the styles of this
# branch. The release is installed before its files change, so that its version is the tag's.
# v0.2.0 doesn't have sphinx-sitemap in its docs group: it is added to the release's environment,
# beside the versions of the release's lock
.PHONY: docs_release
docs_release:
	test -n "$(LATEST_TAG)"
	rm -rf $(RELEASE_DIR) docs/_build/html/stable
	git -c advice.detachedHead=false clone --quiet --branch $(LATEST_TAG) . $(RELEASE_DIR)
	uv sync --project $(RELEASE_DIR) --locked --group docs --extra ui
	uv pip install --python $(RELEASE_DIR)/.venv 'sphinx-sitemap==2.9.1'
	cp docs/conf.py $(RELEASE_DIR)/docs/
	cp -R docs/_static docs/_templates $(RELEASE_DIR)/docs/
	COMPOSEUI_HPC_DOCS_REF=$(LATEST_TAG) COMPOSEUI_HPC_DOCS_LATEST_TAG=$(LATEST_TAG) \
		uv run --project $(RELEASE_DIR) --no-sync \
		sphinx-build -W --keep-going -b html $(RELEASE_DIR)/docs docs/_build/html/stable
	uv run --no-sync python docs/merge_sitemaps.py docs/_build/html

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
