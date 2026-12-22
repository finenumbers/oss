.PHONY: up down build logs test ps clean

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

test:
	docker compose exec -T backend pytest -v

clean:
	docker compose down -v
