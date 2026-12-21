.PHONY: install up test lint sim check
install:
	uv sync --frozen
up:
	docker compose -f docker-compose.yml -f local.yml up -d --build --wait
lint:
	uv run --frozen ruff check app tests scripts load_tests
	uv run --frozen mypy app
test:
	uv run --frozen python -m pytest -q
sim:
	uv run --frozen python scripts/simulator.py --orders 300
check: lint test
