"""HTTP-клиент сбора: условные запросы, вежливые паузы, ограничение размера, защита от SSRF.

Клиент честно представляется своим User-Agent и не имитирует браузер: если источник
блокирует автоматический доступ, это фиксируется в журнале как «blocked», а не обходится.
"""
from __future__ import annotations

import ipaddress
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from .config import Settings
from .timeutil import utcnow

FEED_ACCEPT = "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5"
PAGE_ACCEPT = "text/html, application/xhtml+xml;q=0.9, application/pdf;q=0.8, */*;q=0.5"
_KEEP_HEADERS = ("date", "etag", "last-modified", "content-type", "content-length", "server",
                 "cache-control", "expires", "age", "via", "x-cache", "content-language")
_REDIRECTS = {301, 302, 303, 307, 308}
_MAX_HOPS = 6


@dataclass
class FetchResult:
    url: str
    started_at: datetime
    outcome: str = "error"  # ok | not_modified | blocked | error
    status: int | None = None
    final_url: str | None = None
    body: bytes | None = None
    headers: dict[str, Any] = field(default_factory=dict)
    etag: str | None = None
    last_modified: str | None = None
    content_type: str | None = None
    duration_ms: int = 0
    error: str | None = None


class Fetcher:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None) -> None:
        self.settings = settings
        self._guard_hosts = transport is None and not settings.allow_private_hosts
        self._client = httpx.Client(
            transport=transport,
            timeout=httpx.Timeout(settings.http_timeout_seconds, connect=min(20.0, settings.http_timeout_seconds)),
            follow_redirects=False,
            headers={"User-Agent": settings.user_agent, "Accept-Language": "en, *;q=0.5"},
        )
        self._lock = threading.Lock()
        self._next_slot: dict[str, float] = {}
        self._public_cache: dict[str, bool] = {}

    def close(self) -> None:
        self._client.close()

    # ------------------------------------------------------------------ служебное

    def _throttle(self, host: str) -> None:
        """Не чаще одного запроса к хосту за host_min_interval_seconds."""
        interval = self.settings.host_min_interval_seconds
        if interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            slot = max(self._next_slot.get(host, 0.0), now)
            self._next_slot[host] = slot + interval
        delay = slot - now
        if delay > 0:
            time.sleep(delay)

    def _is_public(self, host: str) -> bool:
        """Запрещает обращения к внутренним адресам (источник добавляется через интерфейс)."""
        if not self._guard_hosts:
            return True
        cached = self._public_cache.get(host)
        if cached is not None:
            return cached
        ok = True
        try:
            for info in socket.getaddrinfo(host, None):
                ip = ipaddress.ip_address(info[4][0])
                if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                        or ip.is_reserved or ip.is_unspecified):
                    ok = False
                    break
        except (socket.gaierror, ValueError):
            ok = True  # ошибка DNS проявится при соединении
        self._public_cache[host] = ok
        return ok

    # ------------------------------------------------------------------ загрузка

    def fetch(
        self,
        url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        accept: str = FEED_ACCEPT,
        max_bytes: int | None = None,
    ) -> FetchResult:
        result = FetchResult(url=url, started_at=utcnow())
        started = time.monotonic()
        limit = max_bytes or self.settings.http_max_bytes
        for attempt in range(2):
            try:
                self._fetch_once(result, etag, last_modified, accept, limit)
                break
            except httpx.TimeoutException as exc:
                result.outcome, result.error = "error", f"Таймаут: {type(exc).__name__}"
            except httpx.HTTPError as exc:
                result.outcome, result.error = "error", f"Сетевая ошибка: {type(exc).__name__}: {exc}"[:400]
            if attempt == 0:
                time.sleep(1.5 if self._guard_hosts else 0)
        result.duration_ms = int((time.monotonic() - started) * 1000)
        return result

    def _fetch_once(self, result: FetchResult, etag: str | None, last_modified: str | None,
                    accept: str, limit: int) -> None:
        current = result.url
        for hop in range(_MAX_HOPS):
            parts = urlsplit(current)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                result.outcome, result.error = "error", f"Недопустимый адрес: {current[:200]}"
                return
            host = parts.hostname.lower()
            if not self._is_public(host):
                result.outcome, result.error = "blocked", f"Адрес {host} относится к внутренней сети — запрос отклонён"
                return
            self._throttle(host)
            headers = {"Accept": accept}
            if hop == 0:
                if etag:
                    headers["If-None-Match"] = etag
                if last_modified:
                    headers["If-Modified-Since"] = last_modified
            with self._client.stream("GET", current, headers=headers) as resp:
                if resp.status_code in _REDIRECTS and resp.headers.get("location"):
                    current = urljoin(current, resp.headers["location"])
                    continue
                result.status = resp.status_code
                result.final_url = current
                result.headers = {k: resp.headers[k] for k in _KEEP_HEADERS if k in resp.headers}
                result.etag = resp.headers.get("etag")
                result.last_modified = resp.headers.get("last-modified")
                result.content_type = resp.headers.get("content-type")
                result.error = None
                if resp.status_code == 304:
                    result.outcome = "not_modified"
                    return
                if resp.status_code in (401, 403, 429, 451):
                    result.outcome, result.error = "blocked", f"Источник отклонил запрос: HTTP {resp.status_code}"
                    return
                if resp.status_code != 200:
                    result.outcome, result.error = "error", f"HTTP {resp.status_code}"
                    return
                chunks: list[bytes] = []
                size = 0
                for chunk in resp.iter_bytes():
                    size += len(chunk)
                    if size > limit:
                        result.outcome, result.error = "error", f"Ответ больше допустимого размера ({limit} байт)"
                        return
                    chunks.append(chunk)
                result.body = b"".join(chunks)
                result.outcome = "ok"
                return
        result.outcome, result.error = "error", "Слишком много перенаправлений"
