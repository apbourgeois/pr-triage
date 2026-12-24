.PHONY: check test synth

check:
	uv run --frozen ruff check .
	uv run --frozen ruff format --check .
	uv run --frozen mypy --strict worker evals
	pnpm --filter infra typecheck

test:
	uv run --frozen pytest
	pnpm --filter infra test

synth:
	pnpm --filter infra synth
