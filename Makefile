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
