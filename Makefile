.PHONY: install lint format test eval eval-live demo schemas hygiene tf-check playground deploy

install:
	uv sync --dev

lint:
	uv run ruff check finops_agent tests eval scripts
	uv run ruff format --check finops_agent tests eval scripts

format:
	uv run ruff check --fix finops_agent tests eval scripts
	uv run ruff format finops_agent tests eval scripts

test:
	uv run pytest -v

eval:
	uv run python eval/run_eval.py --mode offline --min-pass-rate 1.0

eval-live:
	uv run python eval/run_eval.py --mode live --num-runs 1

demo:
	uv run python -m finops_agent.runner --offline-demo

schemas:
	uv run python -m finops_agent.runner --export-schemas schemas/tools_schema.json

hygiene:
	uv run python scripts/check_hygiene.py

tf-check:
	terraform -chdir=terraform fmt -check -recursive
	terraform -chdir=terraform init -backend=false
	terraform -chdir=terraform validate

playground:
	uv run adk web .

deploy:
	agents-cli deploy
