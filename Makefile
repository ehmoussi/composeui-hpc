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
	uv run --locked --all-extras mypy \
		--config-file pyproject.toml \
		--package composeui_hpc \
		--package tests \
		--show-traceback

# pyright, pyrefly and ty check the tests only (`[tool.pyright]`, `[tool.pyrefly]` and
# `[tool.ty]` in pyproject.toml)
.PHONY: pyright
pyright:
	uv run --locked --all-extras pyright

.PHONY: pyrefly
pyrefly:
	uv run --locked --all-extras pyrefly check

.PHONY: ty
ty:
	uv run --locked --all-extras ty check

.PHONY: check
check: format lint_fix mypy pyright pyrefly ty

# the test workers (pytest-xdist): a number, such as `make test PYTEST_WORKERS=8` on a machine
# that runs out of memory with a worker per CPU
PYTEST_WORKERS ?= auto

# the documentation site (Sphinx + MyST): the guides and the API reference, in docs/_build/html;
# any warning fails it
.PHONY: docs
docs:
	uv run --group docs sphinx-build -W --keep-going -b html docs docs/_build/html

.PHONY: test
# in parallel, a worker per CPU by default, with coverage of src/
test:
	uv run pytest tests -n $(PYTEST_WORKERS) --cov=src --cov-report=term-missing:skip-covered
