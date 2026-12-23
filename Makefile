.PHONY: help sandbox-image up pull down restart logs build smoke test footprint clean

help:
	@echo "make sandbox-image  build the ephemeral sandbox image (sandbox-runtime:latest)"
	@echo "make pull           pull GHCR images and start the manager (production)"
	@echo "make up             build locally + start the manager (requires .env)"
	@echo "make down           stop the manager"
	@echo "make logs           tail manager logs"
	@echo "make smoke          create a sandbox, run a command, destroy it"
	@echo "make test           run the end-to-end test with a fake docker engine"
	@echo "make footprint      wheels on disk, import time, startup peak RSS"
	@echo "make clean          remove manager + all sandbox containers/volumes/networks"

sandbox-image:
	docker build -t $(or $(SANDBOX_IMAGE),sandbox-runtime:latest) ./sandbox

build:
	docker compose build

pull:
	docker compose pull
	docker compose up -d
	@echo "console: http://$${SANDBOX_MANAGER_BIND:-0.0.0.0}:55221"

up: sandbox-image
	docker compose up -d --build
	@echo "console: http://$${SANDBOX_MANAGER_BIND:-0.0.0.0}:55221"

down:
	docker compose down

logs:
	docker compose logs -f manager

smoke:
	@python3 scripts/sandboxctl.py create --name smoke --ttl 300 --json > /tmp/sbx.json
	@python3 -c "import json;print(json.load(open('/tmp/sbx.json'))['id'])" > /tmp/sbx.id
	@python3 scripts/sandboxctl.py exec $$(cat /tmp/sbx.id) -- bash -lc "id && ls -al /workspace && python3 -V"
	@python3 scripts/sandboxctl.py rm $$(cat /tmp/sbx.id)

test:
	python3 tests/test_e2e.py

footprint:
	@python3 scripts/footprint.py --top 12

clean:
	-docker compose down -v
	-@docker ps -aq --filter "label=sandbox.managed=true" | xargs -r docker rm -f
	-@docker volume ls -q --filter "label=sandbox.managed=true" | xargs -r docker volume rm -f
	-@docker network ls -q --filter "label=sandbox.managed=true" | xargs -r docker network rm
