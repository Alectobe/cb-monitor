from __future__ import annotations

import dataclasses
import os
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Callable
from xml.sax.saxutils import escape

import httpx
import pytest

from cbmonitor import db as database
from cbmonitor.bootstrap import bootstrap
from cbmonitor.collector import Collector
from cbmonitor.config import BASE_DIR, get_settings

FIXTURES = Path(__file__).parent / "fixtures"

FRB_ALL = "https://www.federalreserve.gov/feeds/press_all.xml"
FRB_MONETARY = "https://www.federalreserve.gov/feeds/press_monetary.xml"
FRB_SPEECHES = "https://www.federalreserve.gov/feeds/speeches.xml"
BOJ_EN = "https://www.boj.or.jp/en/rss/whatsnew.xml"
BOJ_JA = "https://www.boj.or.jp/rss/whatsnew.xml"
BIS_SPEECHES = "https://www.bis.org/doclist/cbspeeches.rss"
ALL_FEEDS = (FRB_ALL, FRB_MONETARY, FRB_SPEECHES, BOJ_EN, BOJ_JA, BIS_SPEECHES)

# По умолчанию тесты идут на SQLite во временном каталоге. Тот же набор на PostgreSQL:
#   CBM_TEST_DATABASE_URL=postgresql+psycopg://postgres:test@127.0.0.1:55432/cbm_test pytest
# База очищается перед каждым тестом — указывайте только отдельную тестовую базу.
TEST_DATABASE_URL = os.environ.get("CBM_TEST_DATABASE_URL", "").strip()


def _reset_test_database(url: str) -> None:
    """Очищает тестовую базу PostgreSQL. Таблицы не пересоздаются, а очищаются: DDL в контейнере медленный."""
    from sqlalchemy import create_engine, inspect, text

    from cbmonitor.models import Base

    database.dispose()
    engine = create_engine(url)
    with engine.begin() as conn:
        existing = set(inspect(conn).get_table_names())
        tables = [t.name for t in Base.metadata.sorted_tables if t.name in existing]
        if tables:
            conn.execute(text(f"TRUNCATE {', '.join(chr(34) + t + chr(34) for t in tables)} RESTART IDENTITY CASCADE"))
    engine.dispose()


def hours_ago(hours: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=hours)


def rss(items: list[dict], title: str = "Test feed", language: str | None = "en") -> bytes:
    """Собирает ленту RSS 2.0. Ключи элемента: title, link, guid, description, pubDate (datetime|str|None)."""
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', '<rss version="2.0"><channel>', f"<title>{escape(title)}</title>"]
    if language:
        parts.append(f"<language>{language}</language>")
    for it in items:
        parts.append("<item>")
        parts.append(f"<title>{escape(it['title'])}</title>")
        if it.get("link"):
            parts.append(f"<link>{escape(it['link'])}</link>")
        if it.get("guid"):
            parts.append(f"<guid>{escape(it['guid'])}</guid>")
        if it.get("description"):
            parts.append(f"<description>{escape(it['description'])}</description>")
        pub = it.get("pubDate")
        if isinstance(pub, datetime):
            pub = format_datetime(pub)
        if pub:
            parts.append(f"<pubDate>{escape(pub)}</pubDate>")
        parts.append("</item>")
    parts.append("</channel></rss>")
    return "\n".join(parts).encode("utf-8")


@pytest.fixture()
def settings(tmp_path):
    base = get_settings()
    if TEST_DATABASE_URL:
        _reset_test_database(TEST_DATABASE_URL)
    return dataclasses.replace(
        base,
        data_dir=tmp_path / "data",
        database_url=TEST_DATABASE_URL,
        service_token="test-service-token",
        collector_url="",
        annotator_url="",
        registry_path=FIXTURES / "registry.yaml",
        taxonomy_path=BASE_DIR / "config" / "taxonomy.yaml",
        demo_mode=True,
        scheduler_enabled=False,
        host_min_interval_seconds=0.0,
        fetch_workers=2,
        allow_private_hosts=True,
        page_capture_enabled=True,
        page_capture_per_run=50,
        page_capture_max_age_days=14,
        max_item_age_days=60,
        llm_provider="",
    )


@pytest.fixture()
def app_db(settings):
    """Чистая БД с тестовым реестром и демо-пользователями."""
    bootstrap(settings)
    yield settings
    database.dispose()


class Routes:
    """Управляемые ответы «сети» для тестов сбора."""

    def __init__(self) -> None:
        self.responses: dict[str, tuple[int, bytes, dict[str, str]]] = {}
        self.handlers: dict[str, Callable[[httpx.Request], httpx.Response]] = {}
        self.requests: list[httpx.Request] = []

    def feed(self, url: str, items: list[dict], *, etag: str | None = None, status: int = 200, **kw) -> None:
        headers = {"content-type": "application/rss+xml; charset=utf-8"}
        if etag:
            headers["etag"] = etag
        self.responses[url] = (status, rss(items, **kw), headers)

    def page(self, url: str, html: str, status: int = 200, content_type: str = "text/html; charset=utf-8") -> None:
        self.responses[url] = (status, html.encode("utf-8"), {"content-type": content_type})

    def raw(self, url: str, status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
        self.responses[url] = (status, body, headers or {})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url in self.handlers:
            return self.handlers[url](request)
        if url not in self.responses:
            if url.endswith("/robots.txt"):
                return httpx.Response(404)
            return httpx.Response(404, content=b"not found")
        status, body, headers = self.responses[url]
        etag = headers.get("etag")
        if etag and request.headers.get("if-none-match") == etag:
            return httpx.Response(304, headers={"etag": etag})
        return httpx.Response(status, content=body, headers=headers)


@pytest.fixture()
def routes():
    return Routes()


@pytest.fixture()
def collector(app_db, routes):
    # неописанные ленты отвечают пустой лентой, чтобы тесты описывали только нужное
    for url in ALL_FEEDS:
        routes.feed(url, [])
    c = Collector(app_db, transport=httpx.MockTransport(routes))
    yield c
    c.fetcher.close()
