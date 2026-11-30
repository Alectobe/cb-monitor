# syntax=docker/dockerfile:1
# Образ приложения ЦБ-Монитора. Один образ на сервисы api, collector, annotator и разовую
# подготовку базы (migrate): роль задаёт команда запуска, см. docker-compose.yml.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# зависимости отдельным слоем: правка кода не вызывает их переустановку
COPY requirements.txt requirements-llm.txt constraints.txt ./
RUN pip install -r requirements.txt -r requirements-llm.txt -c constraints.txt

COPY cbmonitor ./cbmonitor
COPY config ./config

# непривилегированный пользователь; каталоги томов создаются заранее с его владельцем —
# Docker перенесёт владельца в пустые именованные тома при первом подключении
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin cbm \
 && mkdir -p /data/snapshots /run/cbmonitor \
 && chown -R cbm:cbm /data /run/cbmonitor

USER cbm

ENV CBM_DATA_DIR=/data \
    CBM_HOST=0.0.0.0 \
    CBM_SERVICE_TOKEN_FILE=/run/cbmonitor/service-token

EXPOSE 8000 8001 8002
CMD ["python", "-m", "cbmonitor", "api"]
