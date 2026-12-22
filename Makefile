.PHONY: up down logs loop test lint

up:
	docker compose up -d

down:
	docker compose down

logs:
	docker compose logs -f inference

loop:
	python -m platos_engine --config configs/thor_128gb.yaml

test:
	pytest -q

lint:
	ruff check .
