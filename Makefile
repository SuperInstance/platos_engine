PYTHON ?= python3

.PHONY: install up down logs loop demo test lint format-check types smoke build check

install:
	$(PYTHON) -m pip install -e ".[dev]"

up:
	docker compose up -d

down:
	docker compose down

logs:
	docker compose logs -f inference

loop:
	$(PYTHON) -m platos_engine --config configs/thor_128gb.yaml

demo:
	$(PYTHON) -m platos_engine.demo

test:
	$(PYTHON) -m pytest -q

lint:
	$(PYTHON) -m ruff check .

format-check:
	$(PYTHON) -m ruff format --check .

types:
	$(PYTHON) -m mypy

smoke:
	$(PYTHON) -m platos_engine --help > /dev/null
	$(PYTHON) -m platos_engine --config configs/thor_128gb.yaml --check

build:
	$(PYTHON) -m build

check: lint format-check types test smoke build
