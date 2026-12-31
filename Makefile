# TELOS developer and operator tasks. `make help` lists them.
SHELL := /bin/bash
VENV ?= .venv
PY   := $(VENV)/bin/python
BIN  := $(VENV)/bin

.DEFAULT_GOAL := help
.PHONY: help venv install lint typecheck test test-fast e2e check verify bench data dashboards bler \
        run-emulation run-hardware up-emulation up-hardware down secrets docker-build 5g-up 5g-down release-check clean

help:  ## show this help
	@grep -E '^[a-zA-Z0-9_-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  \033[1m%-16s\033[0m %s\n", $$1, $$2}'

venv:  ## create the virtual environment and install TELOS (+ dev tools)
	./scripts/bootstrap.sh

install: venv  ## alias of venv

lint:  ## ruff
	$(BIN)/ruff check src tests

typecheck:  ## mypy
	$(BIN)/mypy src

test-fast:  ## unit tests only (about 30 s)
	$(BIN)/pytest tests/unit -q

test:  ## everything except the kernel namespace tests
	$(BIN)/pytest -q -m "not netns"

e2e:  ## end-to-end tests incl. closed-loop acceptance, real broker, kernel data plane (needs root for netns tests)
	$(BIN)/pytest tests/e2e -q

check: lint typecheck test  ## lint + types + tests

verify:  ## closed-loop acceptance verification (emulation)
	$(BIN)/telos verify

bench:  ## link-adaptation benchmark -> docs/benchmarks.md
	$(BIN)/telos bench --steps 20000 --out docs/benchmarks.md

data:  ## generate the emulation IQ capture and PCAP
	$(BIN)/telos gen-data

dashboards:  ## regenerate the Grafana dashboards
	$(BIN)/telos dashboards --out deploy/grafana/dashboards

bler:  ## regenerate the BLER abstraction tables from the real modem (about 2 minutes)
	$(BIN)/telos gen-bler --frames 50

run-emulation:  ## run natively in emulation mode (console on http://127.0.0.1:8080/)
	$(BIN)/telos run --mode emulation

run-hardware:  ## run natively in hardware mode
	./scripts/run-hardware.sh

secrets:  ## create the API token used by docker compose
	./scripts/gen-secrets.sh

up-emulation: secrets  ## docker compose: full stack, no hardware
	docker compose --env-file env/emulation.env --profile emulation up --build

up-hardware: secrets  ## docker compose: full stack with SDR + real NICs (needs the SoapyPlutoSDR submodule)
	git submodule update --init third_party/SoapyPlutoSDR
	docker compose --env-file env/hardware.env --profile hardware up --build

down:  ## stop the docker compose stack
	docker compose --env-file env/emulation.env --profile emulation --profile hardware down

docker-build:  ## build the slim image
	docker build -f deploy/docker/Dockerfile --build-arg FLAVOR=slim -t telos-platform:slim .

5g-up:  ## start the 5G reference lab (Open5GS + UERANSIM)
	./scripts/5g-lab.sh up

5g-down:  ## stop the 5G reference lab
	./scripts/5g-lab.sh down

release-check:  ## clean-room lint + types + tests + acceptance
	./scripts/verify-release.sh

clean:  ## remove caches and generated captures
	rm -rf .pytest_cache .mypy_cache .ruff_cache build dist *.egg-info data/iq logs
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
