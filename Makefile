.PHONY: data run e2e stress detectors eval check lint test

# The drop was extracted on 2026-02-01; date-window rules are judged against that day.
AS_OF ?= 2026-02-01

data:
	uv run python scripts/generate_data.py

run:
	uv run pipeline-builder run --raw data/raw --out generated --report outputs --truth data/ground_truth --as-of $(AS_OF)

e2e: data run

stress:
	uv run python scripts/stress_defect_rate.py

detectors:
	uv run python scripts/compare_detectors.py

# Deterministic investigator and a scripted model; neither calls a paid API. The real-model
# arm runs only by hand: pipeline-builder eval --arm real --confirm-spend
eval:
	uv run pipeline-builder eval --arm deterministic
	uv run pipeline-builder eval --arm mock

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy

test:
	uv run pytest -q

check: lint test
