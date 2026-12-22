.PHONY: up down build logs ps test-db-init test test-frontend test-all check clean

POSTGRES_USER ?= oss
POSTGRES_PASSWORD ?= oss_dev_password
TEST_DB ?= finenumbers_oss_test

up:
	docker compose up -d --build

down:
	docker compose down

build:
	docker compose build

logs:
	docker compose logs -f --tail=100

ps:
	docker compose ps

# Idempotently provision isolated test database (never touches live finenumbers_oss)
test-db-init:
	@docker compose exec -T db sh -c 'psql -U "$$0" -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '\''$$1'\''" | grep -q 1 || createdb -U "$$0" "$$1"' "$(POSTGRES_USER)" "$(TEST_DB)"
	@docker compose exec -T db psql -U "$(POSTGRES_USER)" -d "$(TEST_DB)" -c "CREATE EXTENSION IF NOT EXISTS pg_trgm;" >/dev/null

# Run backend pytest suite as non-root against isolated finenumbers_oss_test
test: test-db-init
	docker compose exec -T -u 65534:65534 -e HOME=/tmp \
		-e DATABASE_URL="postgresql://$(POSTGRES_USER):$(POSTGRES_PASSWORD)@db:5432/$(TEST_DB)" \
		backend pytest -v

# Run frontend typecheck, Vitest unit tests, and production build inside Docker
test-frontend:
	docker run --rm -v "$(CURDIR)/frontend:/app" -w /app node:22-alpine \
		sh -c "npm ci && npm run typecheck && npm run test && npm run build"

test-all: test test-frontend

check:
	docker compose ps
	docker compose exec -T web nginx -t
	docker compose exec -T backend id
	docker compose exec -T worker id
	docker compose exec -T ftp id
	docker compose exec -T web id
	docker compose exec -T backend python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2).read().decode())"

clean:
	docker compose down -v
