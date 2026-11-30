"""Сервисы и связь между ними.

Состав при раздельном запуске (docker-compose.yml):

  web        nginx: веб-интерфейс и прокси /api → api; единственный опубликованный порт
  api        пользователи, карточки, проверка, экспорт, аудит; в интернет не ходит
  collector  планировщик и сбор источников, копии страниц; внутренний HTTP API (этот модуль)
  annotator  ИИ-аннотации (необязательно); внутренний HTTP API (этот модуль)
  db         PostgreSQL — общая база; запись сериализована блокировкой в самой базе (см. db.py)

API обращается к сборщику и аннотатору по внутренней сети с общим служебным токеном
(заголовок ``X-CBM-Service-Token``). При запуске одним процессом те же операции выполняются
внутри процесса: ``LocalCollector`` повторяет интерфейс ``RemoteCollector``.
"""
from __future__ import annotations

import hmac
import logging
from contextlib import asynccontextmanager
from typing import Any, Optional

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import __version__
from . import db as database
from .annotate import AnnotationWorker
from .collector import Collector
from .config import Settings
from .llm import Annotator

log = logging.getLogger("cbmonitor.services")

SERVICE_HEADER = "x-cbm-service-token"
STATUS_TIMEOUT = 3.0      # состояние запрашивается при каждом обновлении шапки — ждать долго нельзя
PREVIEW_TIMEOUT = 120.0   # пробный разбор загружает страницу источника


class ServiceUnavailable(Exception):
    """Внутренний сервис не ответил или ответил ошибкой."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


_IDLE = {"running": False, "phase": None, "done": 0, "total": 0, "started_at": None, "finished_at": None, "last": None}


# ----------------------------------------------------------------------------- сборщик

class LocalCollector:
    """Сборщик внутри процесса API (запуск одним процессом)."""

    def __init__(self, collector: Collector, scheduler: bool) -> None:
        self.collector = collector
        self.scheduler = scheduler

    def status(self) -> dict[str, Any]:
        return {**self.collector.status, "available": True, "scheduler": self.scheduler}

    def start_run(self, source_ids: list[int] | None) -> bool:
        return self.collector.start_background(source_ids=source_ids, trigger="manual")

    def preview(self, source_id: int) -> dict[str, Any]:
        return self.collector.preview(source_id)

    def llm_state(self) -> dict[str, Any]:
        settings = self.collector.settings
        return {"enabled": settings.llm_provider == "anthropic", "model": settings.llm_model,
                "disabled_reason": self.collector.llm_disabled}

    def close(self) -> None:
        self.collector.stop()


class _RemoteService:
    name = "сервис"

    def __init__(self, base_url: str, token: str, client: httpx.Client | None = None) -> None:
        if not base_url:
            raise RuntimeError(f"Не задан адрес сервиса «{self.name}»")
        self._own = client is None
        self.client = client or httpx.Client(base_url=base_url, timeout=STATUS_TIMEOUT)
        self.token = token

    def request(self, method: str, path: str, *, timeout: float = STATUS_TIMEOUT, **kw: Any) -> httpx.Response:
        try:
            response = self.client.request(method, path, headers={SERVICE_HEADER: self.token}, timeout=timeout, **kw)
        except httpx.HTTPError as exc:
            raise ServiceUnavailable(f"Сервис «{self.name}» недоступен: {type(exc).__name__}") from exc
        if response.status_code in (401, 403):
            raise ServiceUnavailable(f"Сервис «{self.name}» отклонил служебный токен — проверьте CBM_SERVICE_TOKEN")
        if response.status_code >= 500:
            raise ServiceUnavailable(f"Сервис «{self.name}» ответил ошибкой {response.status_code}")
        return response

    def close(self) -> None:
        if self._own:
            self.client.close()


class RemoteCollector(_RemoteService):
    """Сборщик — отдельный сервис; API обращается к его внутреннему HTTP API."""

    name = "сборщик"

    def status(self) -> dict[str, Any]:
        try:
            return {**self.request("GET", "/status").json(), "available": True}
        except ServiceUnavailable as exc:
            # шапка интерфейса должна показать проблему, а не сломаться
            return {**_IDLE, "available": False, "error": exc.message, "scheduler": False}

    def start_run(self, source_ids: list[int] | None) -> bool:
        response = self.request("POST", "/runs", json={"source_ids": source_ids or None, "trigger": "manual"})
        return response.status_code == 202

    def preview(self, source_id: int) -> dict[str, Any]:
        response = self.request("POST", f"/sources/{source_id}/preview", timeout=PREVIEW_TIMEOUT)
        if response.status_code == 404:
            raise KeyError(source_id)
        return response.json()


class RemoteAnnotator(_RemoteService):
    name = "аннотатор"

    def llm_state(self) -> dict[str, Any]:
        try:
            state = self.request("GET", "/status").json()
        except ServiceUnavailable as exc:
            # сервис не запущен (профиль llm не включён) или не отвечает — аннотаций сейчас нет
            return {"enabled": False, "model": None, "disabled_reason": exc.message}
        return {"enabled": state.get("enabled", False), "model": state.get("model"),
                "disabled_reason": state.get("disabled_reason")}


# ----------------------------------------------------------------------------- внутренние API

def service_token_guard(settings: Settings):  # noqa: ANN201
    """Зависимость FastAPI: запрос к внутреннему API — только с верным служебным токеном."""

    def guard(request: Request) -> None:
        if not settings.service_token:
            raise HTTPException(status_code=503, detail="Служебный токен не задан (CBM_SERVICE_TOKEN)")
        given = request.headers.get(SERVICE_HEADER, "")
        if not hmac.compare_digest(given.encode(), settings.service_token.encode()):
            raise HTTPException(status_code=403, detail="Неверный служебный токен")

    return guard


def _health(service: str) -> JSONResponse:
    ok = database.ping()
    return JSONResponse({"service": service, "version": __version__, "ok": ok, "database": ok},
                        status_code=200 if ok else 503)


class RunIn(BaseModel):
    source_ids: Optional[list[int]] = Field(default=None, max_length=500)
    trigger: str = Field(default="manual", max_length=16)


def create_collector_app(settings: Settings, *, scheduler: bool = True,
                         transport: httpx.BaseTransport | None = None) -> FastAPI:
    """Сервис сбора: планировщик опроса источников и внутренний HTTP API для API-сервиса."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # noqa: ANN202
        database.configure(settings)
        settings.snapshots_dir.mkdir(parents=True, exist_ok=True)
        # аннотации здесь не готовятся: для них есть отдельный сервис
        collector = Collector(settings, transport, annotations=False)
        app.state.collector = collector
        if scheduler and settings.scheduler_enabled:
            collector.start()
        try:
            yield
        finally:
            collector.stop()
            database.dispose()

    app = FastAPI(title="ЦБ-Монитор: сборщик", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    guarded = [Depends(service_token_guard(settings))]

    @app.get("/health")
    def health() -> JSONResponse:
        return _health("collector")

    @app.get("/status", dependencies=guarded)
    def status() -> dict[str, Any]:
        return {**app.state.collector.status, "scheduler": bool(scheduler and settings.scheduler_enabled)}

    @app.post("/runs", dependencies=guarded)
    def start_run(body: RunIn) -> JSONResponse:
        started = app.state.collector.start_background(source_ids=body.source_ids, trigger=body.trigger)
        if not started:
            return JSONResponse({"started": False, "detail": "Сбор уже выполняется"}, status_code=409)
        return JSONResponse({"started": True}, status_code=202)

    @app.post("/sources/{source_id}/preview", dependencies=guarded)
    def preview(source_id: int) -> dict[str, Any]:
        try:
            return app.state.collector.preview(source_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Источник не найден") from exc

    return app


def create_annotator_app(settings: Settings, *, annotator: Annotator | None = None, loop: bool = True) -> FastAPI:
    """Сервис ИИ-аннотаций: периодически аннотирует новые карточки; ключ Claude API есть только у него."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # noqa: ANN202
        database.configure(settings)
        worker = AnnotationWorker(settings, annotator)
        app.state.worker = worker
        if not worker.enabled:
            log.warning("Аннотации выключены: задайте CBM_LLM_PROVIDER=anthropic и учётные данные Claude API")
        elif loop:
            worker.start()
        try:
            yield
        finally:
            worker.stop()
            database.dispose()

    app = FastAPI(title="ЦБ-Монитор: аннотации", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    guarded = [Depends(service_token_guard(settings))]

    @app.get("/health")
    def health() -> JSONResponse:
        return _health("annotator")

    @app.get("/status", dependencies=guarded)
    def status() -> dict[str, Any]:
        return app.state.worker.state()

    @app.post("/runs", dependencies=guarded)
    def run_now() -> dict[str, Any]:
        """Внеочередной проход (синхронно): удобно для проверки настройки."""
        return {"annotated": app.state.worker.run_once()}

    return app
