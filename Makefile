PYTHON ?= python3
LINT_TARGETS := pyenvisalink tests fuzz setup.py

.PHONY: ci format format-check lint test coverage build

ci: format-check lint coverage build

format:
	$(PYTHON) -m isort $(LINT_TARGETS)
	$(PYTHON) -m black $(LINT_TARGETS)

format-check:
	$(PYTHON) -m isort --check --diff $(LINT_TARGETS)
	$(PYTHON) -m black --check --diff $(LINT_TARGETS)

lint:
	$(PYTHON) -m flake8 $(LINT_TARGETS)

test:
	$(PYTHON) -W error::DeprecationWarning -m unittest discover -s tests -t . -v

coverage:
	$(PYTHON) -W error::DeprecationWarning -m coverage run -m unittest discover -s tests -t . -v
	$(PYTHON) -m coverage xml
	$(PYTHON) -m coverage report

build:
	rm -rf dist
	$(PYTHON) -m build --no-isolation
