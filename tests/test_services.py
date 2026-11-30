"""Раздельные сервисы: API обращается к сборщику и аннотатору по HTTP со служебным токеном.

Сервисы поднимаются в одном процессе через TestClient — проверяется контракт между ними,
а не сетевой слой Docker. Сама сборка контейнеров проверяется отдельно (docker compose).
"""
import dataclasses
import sqlite3
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from cbmonitor import db as database
from cbmonitor.api import create_app
from cbmonitor.config import ensure_secret, read_secret
from cbmonitor.llm import Annotator
from cbmonitor.models import AuditLog, Item
from cbmonitor.services import SERVICE_HEADER, create_annotator_app, create_collector_app

from .conftest import ALL_FEEDS, FRB_ALL, hours_ago
from .test_llm import EXCERPT, GOOD, TITLE, FakeClient, reply

HDR = {"x-cbm-request": "1"}
TOKEN = {SERVICE_HEADER: "test-service-token"}


def wait_idle(client: TestClient, path: str = "/api/collect/status", timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = client.get(path).json()
        if not status["running"]:
            return status
        time.sleep(0.05)
    raise AssertionError("сбор не завершился вовремя")


@pytest.fixture()
def collector_service(app_db, routes):
    for url in ALL_FEEDS:
        routes.feed(url, [])
    routes.feed(FRB_ALL, [{"title": TITLE, "link": "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm",
                           "description": EXCERPT, "pubDate": hours_ago(5)}])
    app = create_collector_app(app_db, scheduler=False, transport=httpx.MockTransport(routes))
    with TestClient(app, base_url="http://collector") as client:
        yield client


def login(app, username="demo.admin") -> TestClient:
    client = TestClient(app, headers=HDR)
    assert client.post("/api/auth/demo-login", json={"username": username}).status_code == 200
    return client


# ----------------------------------------------------------------------------- внутренний API сборщика


def test_collector_internal_api_requires_the_service_token(collector_service, app_db):
    assert collector_service.get("/health").json() == {"service": "collector", "version": collector_service.app.version,
                                                       "ok": True, "database": True}
    assert collector_service.get("/status").status_code == 403
    assert collector_service.get("/status", headers={SERVICE_HEADER: "wrong"}).status_code == 403
    assert collector_service.post("/runs", json={}).status_code == 403
    assert collector_service.post("/sources/1/preview").status_code == 403
    status = collector_service.get("/status", headers=TOKEN).json()
    assert status["running"] is False and status["scheduler"] is False
    assert collector_service.post("/sources/99999/preview", headers=TOKEN).status_code == 404

    # без настроенного токена внутренний API не работает вовсе, а не открывается для всех
    open_app = create_collector_app(dataclasses.replace(app_db, service_token=""), scheduler=False)
    with TestClient(open_app) as client:
        assert client.get("/status", headers={SERVICE_HEADER: ""}).status_code == 503


def test_second_run_is_refused_while_the_first_is_running(collector_service):
    collector = collector_service.app.state.collector
    release = threading.Event()
    original = collector.run_once

    def slow_run(**kw):
        release.wait(10)
        return original(**kw)

    collector.run_once = slow_run
    try:
        assert collector_service.post("/runs", json={}, headers=TOKEN).status_code == 202
        # состояние «идёт сбор» выставлено сразу, до фактического начала прохода
        assert collector_service.get("/status", headers=TOKEN).json()["running"] is True
        assert collector_service.post("/runs", json={}, headers=TOKEN).status_code == 409
    finally:
        release.set()
    deadline = time.monotonic() + 30
    while collector.status["running"] and time.monotonic() < deadline:
        time.sleep(0.05)
    assert collector.status["running"] is False and collector.status["last"]["items_new"] == 1


def test_manual_run_waits_for_a_scheduled_pass_instead_of_being_lost(collector_service):
    """Плановый проход уже взял блокировку, но ещё не объявил «идёт сбор» — ручной запуск не должен потеряться."""
    collector = collector_service.app.state.collector
    collector._run_lock.acquire()  # как плановый проход в самом начале
    try:
        assert collector_service.post("/runs", json={}, headers=TOKEN).status_code == 202
        time.sleep(0.3)
        assert collector.status["running"] is True  # ручной проход ждёт очереди
    finally:
        collector._run_lock.release()
    deadline = time.monotonic() + 30
    while collector.status["running"] and time.monotonic() < deadline:
        time.sleep(0.05)
    assert collector.status["last"]["trigger"] == "manual" and collector.status["last"]["items_new"] == 1


# ----------------------------------------------------------------------------- API ↔ сборщик


def test_api_service_runs_collection_and_preview_through_the_collector(collector_service, app_db):
    settings = dataclasses.replace(app_db, collector_url="http://collector")
    app = create_app(settings, mode="api", collector_client=collector_service)
    with TestClient(app, headers=HDR):
        admin, analyst = login(app), login(app, "demo.analyst")
        assert admin.get("/api/health").json() == {"service": "api", "ok": True}

        stats = analyst.get("/api/stats").json()
        assert stats["collector"]["available"] is True and stats["scheduler"] is False
        assert stats["llm"] == {"enabled": False, "model": None, "disabled_reason": None}

        assert analyst.post("/api/collect", json={}).status_code == 403  # права проверяет API, а не сборщик
        assert admin.post("/api/collect", json={}).json() == {"started": True}
        last = wait_idle(admin)["last"]
        assert last["items_new"] == 1 and last["trigger"] == "manual"
        cards = analyst.get("/api/events", params={"q": "FOMC"}).json()["items"]
        assert len(cards) == 1 and cards[0]["doc_type"]["code"] == "policy_decision"
        with database.read_session() as db:
            assert db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "collect.manual")) == 1

        source_id = analyst.get("/api/events/" + str(cards[0]["id"])).json()["items"][0]["source"]["id"]
        preview = admin.post(f"/api/sources/{source_id}/preview").json()
        assert preview["ok"] is True and preview["entries"][0]["title"] == TITLE
        assert admin.post("/api/sources/99999/preview").status_code == 404


def test_api_degrades_clearly_when_the_collector_is_down(app_db):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    down = httpx.Client(base_url="http://collector", transport=httpx.MockTransport(refuse))
    app = create_app(dataclasses.replace(app_db, collector_url="http://collector"), mode="api", collector_client=down)
    with TestClient(app, headers=HDR):
        admin = login(app)
        # лента и карточки работают без сборщика: им нужна только база
        assert admin.get("/api/events").status_code == 200
        collector = admin.get("/api/stats").json()["collector"]
        assert collector["available"] is False and "сборщик" in collector["error"] and collector["running"] is False
        response = admin.post("/api/collect", json={})
        assert response.status_code == 503 and "сборщик" in response.json()["detail"]
        assert admin.post("/api/sources/1/preview").status_code == 503
        with database.read_session() as db:  # неудавшийся запуск не попадает в журнал как выполненный
            assert db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "collect.manual")) == 0


def test_rejected_service_token_is_reported_not_hidden(collector_service, app_db):
    wrong = dataclasses.replace(app_db, collector_url="http://collector", service_token="other-token")
    app = create_app(wrong, mode="api", collector_client=collector_service)
    with TestClient(app, headers=HDR):
        response = login(app).post("/api/collect", json={})
        assert response.status_code == 503 and "служебный токен" in response.json()["detail"]


# ----------------------------------------------------------------------------- аннотатор


def test_annotator_service_annotates_and_reports_state_to_the_api(collector_service, app_db):
    assert collector_service.post("/runs", json={}, headers=TOKEN).status_code == 202
    deadline = time.monotonic() + 30
    while collector_service.app.state.collector.status["running"] and time.monotonic() < deadline:
        time.sleep(0.05)
    with database.read_session() as db:
        assert db.scalars(select(Item).where(Item.title == TITLE)).one().annotation is None  # сборщик не аннотирует

    llm_settings = dataclasses.replace(app_db, llm_provider="anthropic", llm_min_priority="medium")
    client = FakeClient(reply(GOOD))
    annotator_app = create_annotator_app(llm_settings, annotator=Annotator("claude-opus-5-5", client), loop=False)
    with TestClient(annotator_app, base_url="http://annotator") as annotator:
        assert annotator.get("/status").status_code == 403
        assert annotator.get("/status", headers=TOKEN).json()["enabled"] is True
        assert annotator.post("/runs", headers=TOKEN).json() == {"annotated": 1}
        with database.read_session() as db:
            assert db.scalars(select(Item).where(Item.title == TITLE)).one().annotation["title_ru"] == GOOD["title_ru"]

        api_settings = dataclasses.replace(app_db, collector_url="http://collector", annotator_url="http://annotator")
        app = create_app(api_settings, mode="api", collector_client=collector_service, annotator_client=annotator)
        with TestClient(app, headers=HDR):
            llm = login(app, "demo.analyst").get("/api/stats").json()["llm"]
            assert llm == {"enabled": True, "model": "claude-opus-5-5", "disabled_reason": None}


# ----------------------------------------------------------------------------- блокировка записи между процессами


def test_write_transaction_holds_a_database_level_lock(app_db):
    """Пока идёт пишущая транзакция, другой процесс не может начать запись — иначе разветвится журнал аудита."""
    engine = database.get_engine()
    if engine.dialect.name == "sqlite":
        def other_process_can_write() -> bool:
            conn = sqlite3.connect(app_db.db_path, timeout=0, isolation_level=None)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("ROLLBACK")
                return True
            except sqlite3.OperationalError:
                return False
            finally:
                conn.close()
    else:
        def other_process_can_write() -> bool:
            with engine.connect() as conn:  # отдельное соединение — как у другого сервиса
                got = conn.execute(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": database.WRITE_LOCK_KEY}).scalar()
                conn.rollback()
                return bool(got)

    assert other_process_can_write() is True
    with database.write_session() as db:
        db.execute(select(1))
        assert other_process_can_write() is False
    assert other_process_can_write() is True
    with database.read_session() as db:  # чтение блокировку записи не берёт
        db.execute(select(1))
        assert other_process_can_write() is True


def test_service_token_file_is_created_once(tmp_path):
    path = tmp_path / "run" / "service-token"
    assert read_secret(str(path)) == ""
    assert ensure_secret(str(path)) is True
    token = read_secret(str(path))
    assert len(token) >= 40
    assert ensure_secret(str(path)) is False and read_secret(str(path)) == token
