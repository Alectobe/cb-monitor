#!/usr/bin/env bash
# Проверка запущенного стека через веб-шлюз: интерфейс, API, вход, связь API со сборщиком,
# изоляция сетей. Нужен демо-режим (по умолчанию в docker-compose.yml он включён).
#   bash deploy/smoke-test.sh http://127.0.0.1:8080
set -euo pipefail

BASE="${1:-http://127.0.0.1:8080}"
JAR="$(mktemp)"
trap 'rm -f "$JAR"' EXIT

check() { echo "  ✓ $1"; }

curl -fsS "$BASE/api/health" | grep -q '"ok":true' && check "api и база доступны"
curl -fsS "$BASE/" | grep -q '<script type="module"' && check "интерфейс отдаётся шлюзом"
curl -fsSI "$BASE/" | grep -qi '^content-security-policy:' && check "заголовки безопасности на страницах"
[ "$(curl -s -o /dev/null -w '%{http_code}' "$BASE/api/stats")" = "401" ] && check "без входа API отвечает 401"
[ "$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/api/collect")" = "403" ] && check "запрос без CSRF-заголовка отклонён"

curl -fsS -c "$JAR" -H 'x-cbm-request: 1' -H 'content-type: application/json' \
  -d '{"username":"demo.analyst"}' "$BASE/api/auth/demo-login" >/dev/null && check "вход под демо-ролью"
curl -fsS -b "$JAR" "$BASE/api/stats" | python3 -c '
import json, sys
s = json.load(sys.stdin)
assert s["collector"]["available"], s["collector"]
total = s["sources_total"]
assert total > 0, s
print(f"  ✓ api получает состояние сборщика; источников в реестре: {total}")
'

# api работает без выхода в интернет: внешние адреса из его контейнера не разрешаются
if docker compose exec -T api python -c "import socket; socket.getaddrinfo('example.org', 443)" 2>/dev/null; then
  echo "  ✗ у сервиса api есть выход в интернет" >&2
  exit 1
fi
check "у api нет выхода в интернет"
# шлюз не видит ни базу, ни сборщик
if docker compose exec -T web sh -c 'nc -z -w 2 db 5432 || nc -z -w 2 collector 8001' 2>/dev/null; then
  echo "  ✗ шлюзу доступны внутренние сервисы" >&2
  exit 1
fi
check "шлюзу недоступны база и сборщик"
echo "Стек работает."
