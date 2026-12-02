.PHONY: install seed serve test lint drill bench clean

install:
	python -m venv .venv
	.venv/Scripts/python -m pip install -e ".[dev]" || .venv/bin/python -m pip install -e ".[dev]"

seed:
	python -m vestige.cli seed

serve:
	python -m vestige.cli serve --port 8080

test:
	pytest -q

lint:
	python -m pyflakes vestige scripts tests

# 演练要求全新数据目录：先停服务，再删除 data/ 后重跑 seed
drill:
	python scripts/scenarios.py

bench:
	python scripts/bench.py

clean:
	rm -rf build dist *.egg-info .pytest_cache
