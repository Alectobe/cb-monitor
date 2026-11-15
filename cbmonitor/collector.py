"""Сбор: опрос утверждённых источников по расписанию и сохранение копий первоисточников."""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from sqlalchemy import case, delete, or_, select

from . import db as database
from .classify import get_taxonomy
from .config import Settings
from .dedup import AliasIndex
from .events import recompute_event
from .evidence import SnapshotStore, save_snapshot
from .fetcher import PAGE_ACCEPT, Fetcher, FetchResult
from .htmllist import suggest_listings
from .ingest import (
    PAGE_TEXT_MIN,
    IngestContext,
    apply_page_text,
    assess_reliability,
    classify_item,
    ingest_feed,
    normalize_entry,
    page_text_of,
    parse_source,
)
from .llm import Annotator, AnnotatorBusy, AnnotatorUnavailable
from .models import Event, Fetch, Institution, Item, Source
from .normalize import host_matches
from .timeutil import iso_utc, utcnow

log = logging.getLogger("cbmonitor.collector")

PAGE_MAX_BYTES = 8_000_000
FETCH_LOG_DAYS = 30  # сколько хранить записи журнала обращений, не давшие ничего нового
_HTML_TYPES = ("text/html", "application/xhtml+xml")


class RobotsCache:
    """robots.txt источников: копии страниц снимаются только там, где это не запрещено."""

    def __init__(self, fetcher: Fetcher, agent: str) -> None:
        self._fetcher = fetcher
        self._agent = agent.split("/")[0] or "CBMonitor"
        self._rules: dict[str, RobotFileParser | bool] = {}
        self._lock = threading.Lock()

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        with self._lock:
            rules = self._rules.get(origin)
        if rules is None:
            result = self._fetcher.fetch(f"{origin}/robots.txt", accept="text/plain, */*;q=0.5", max_bytes=500_000)
            if result.outcome == "ok" and result.body is not None:
                parser = RobotFileParser()
                parser.parse(result.body.decode("utf-8", errors="replace").splitlines())
                rules = parser
            elif result.status is not None and 400 <= result.status < 500 and result.status not in (401, 403, 429):
                rules = True  # robots.txt отсутствует — ограничений нет
            else:
                rules = False  # недоступен или запрещён — осторожно считаем, что нельзя
            with self._lock:
                self._rules[origin] = rules
        if isinstance(rules, bool):
            return rules
        return rules.can_fetch(self._agent, url)


class Collector:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None,
                 annotator: Annotator | None = None) -> None:
        self.settings = settings
        self.fetcher = Fetcher(settings, transport)
        self.store = SnapshotStore(settings.snapshots_dir)
        self.robots = RobotsCache(self.fetcher, settings.user_agent)
        self._annotator = annotator
        self.llm_disabled: str | None = None  # причина, по которой аннотации отключены до перезапуска
        self._pruned_at: datetime | None = None
        self._run_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.status: dict[str, Any] = {
            "running": False, "phase": None, "done": 0, "total": 0,
            "started_at": None, "finished_at": None, "last": None,
        }

    # ------------------------------------------------------------------ один проход

    def run_once(self, *, source_ids: list[int] | None = None, force: bool = False,
                 trigger: str = "schedule", pages: bool = True) -> dict[str, Any]:
        """Опрос источников, которым пришёл срок (или указанных). Возвращает сводку прохода."""
        if not self._run_lock.acquire(blocking=False):
            return {"skipped": "already_running"}
        summary: dict[str, Any] = {
            "trigger": trigger, "sources": 0, "ok": 0, "not_modified": 0, "unchanged": 0, "blocked": 0,
            "error": 0, "items_new": 0, "items_updated": 0, "pages_captured": 0, "annotated": 0, "errors": [],
        }
        want_pages = pages and self.settings.page_capture_enabled
        want_llm = self.settings.llm_provider == "anthropic" and not self.llm_disabled
        try:
            now = utcnow()
            with database.read_session() as db:
                stmt = select(Source).where(Source.status == "approved")
                if source_ids:
                    stmt = stmt.where(Source.id.in_(source_ids))
                elif not force:
                    stmt = stmt.where(or_(Source.next_due_at.is_(None), Source.next_due_at <= now))
                jobs = [(s.id, s.key, s.url, s.etag, s.last_modified, s.kind) for s in db.scalars(stmt.order_by(Source.id))]
                aliases = AliasIndex(list(db.scalars(select(Institution))))
            if not jobs and not want_pages and not want_llm:
                return summary

            taxonomy = get_taxonomy(self.settings.taxonomy_path)
            ctx = IngestContext(settings=self.settings, taxonomy=taxonomy, store=self.store, aliases=aliases)
            summary["sources"] = len(jobs)

            if jobs:
                self.status.update(running=True, phase="feeds", done=0, total=len(jobs),
                                   started_at=iso_utc(now), finished_at=None)
                with ThreadPoolExecutor(max_workers=max(1, self.settings.fetch_workers)) as pool:
                    futures = {
                        pool.submit(self._fetch_source, url, etag, lm, kind): (sid, key)
                        for sid, key, url, etag, lm, kind in jobs
                    }
                    for future in as_completed(futures):
                        sid, key = futures[future]
                        try:
                            result = future.result()
                            with database.write_session() as db:
                                source = db.get(Source, sid)
                                if source is None:
                                    continue
                                fetch = ingest_feed(db, source, result, ctx, trigger)
                                outcome = fetch.outcome
                                summary[outcome] = summary.get(outcome, 0) + 1
                                summary["items_new"] += fetch.items_new
                                summary["items_updated"] += fetch.items_updated
                                if outcome in ("error", "blocked"):
                                    summary["errors"].append({"source": key, "error": fetch.error})
                        except Exception as exc:  # noqa: BLE001 — сбой одного источника не останавливает проход
                            log.exception("Сбой обработки источника %s", key)
                            summary["error"] += 1
                            summary["errors"].append({"source": key, "error": f"{type(exc).__name__}: {exc}"[:300]})
                        self.status["done"] += 1

            if want_pages:
                summary["pages_captured"] = self.capture_pages()
            if want_llm:
                summary["annotated"] = self.annotate()
            self._prune_fetch_log()
            return summary
        finally:
            self.status.update(running=False, phase=None)
            if summary["sources"] or summary["pages_captured"] or summary["annotated"]:
                self.status.update(finished_at=iso_utc(utcnow()), last=summary)
            self._run_lock.release()

    def _fetch_source(self, url: str, etag: str | None, last_modified: str | None, kind: str) -> FetchResult:
        """Загрузка источника. Страницу со списком запрашиваем, только если это разрешает robots.txt:
        лента RSS предназначена для автоматического чтения, а обычная страница сайта — нет."""
        if kind == "html":
            if not self.robots.allowed(url):
                return FetchResult(url=url, started_at=utcnow(), outcome="blocked",
                                   error="robots.txt источника запрещает автоматический доступ к этой странице")
            return self.fetcher.fetch(url, etag=etag, last_modified=last_modified, accept=PAGE_ACCEPT)
        return self.fetcher.fetch(url, etag=etag, last_modified=last_modified)

    def preview(self, source_id: int, limit: int = 15) -> dict[str, Any]:
        """Пробный разбор источника без записи в базу — чтобы проверить адрес и правила до утверждения."""
        with database.read_session() as db:
            source = db.get(Source, source_id)
            if source is None:
                raise KeyError(source_id)
            inst = source.institution
            _ = inst.domains, inst.timezone  # загрузить до закрытия сессии
        result = self._fetch_source(source.url, None, None, source.kind)
        out: dict[str, Any] = {
            "ok": False, "kind": source.kind, "url": source.url, "final_url": result.final_url,
            "outcome": result.outcome, "http_status": result.status, "bytes": len(result.body or b""),
            "error": result.error, "warning": None, "count": 0, "entries": [], "suggestions": [],
        }
        if result.outcome != "ok" or result.body is None:
            return out
        feed = parse_source(source, result.body, result.content_type)
        out.update(ok=feed.ok, error=feed.error, warning=feed.warning, count=len(feed.entries))
        if source.kind == "html" and not feed.ok:
            out["suggestions"] = suggest_listings(result.body, result.content_type)
        base_url = result.final_url or source.url
        for raw in feed.entries[:limit]:
            entry = normalize_entry(raw, source, inst, feed, base_url)
            if entry is None:
                continue
            out["entries"].append({
                "title": entry.title, "url": entry.link.url if entry.link else None,
                "host_ok": bool(entry.link) and host_matches(entry.link.host, inst.domains or []),
                "published_raw": entry.published_raw,
                "published_at": iso_utc(entry.parsed.utc) if entry.parsed else None,
                "published_local": entry.parsed.local_iso if entry.parsed else None,
                "published_basis": entry.parsed.basis if entry.parsed else None,
                "language": entry.language, "excerpt": entry.excerpt[:200],
            })
        return out

    def _prune_fetch_log(self) -> None:
        """Раз в несколько часов удаляет из журнала обращений старые записи «без изменений».

        Обращения, давшие материалы или ошибку, хранятся бессрочно — это часть доказательств.
        """
        now = utcnow()
        if self._pruned_at and now - self._pruned_at < timedelta(hours=6):
            return
        self._pruned_at = now
        cutoff = now - timedelta(days=FETCH_LOG_DAYS)
        with database.write_session() as db:
            db.execute(delete(Fetch).where(
                Fetch.outcome.in_(("not_modified", "unchanged")), Fetch.snapshot_id.is_(None), Fetch.started_at < cutoff))

    # ------------------------------------------------------------------ копии первоисточников

    def capture_pages(self, limit: int | None = None) -> int:
        """Сохраняет копии страниц для материалов в очереди: сначала высокий приоритет, затем свежие."""
        limit = limit or self.settings.page_capture_per_run
        if limit <= 0:
            return 0
        rank = case((Item.priority == "high", 0), (Item.priority == "medium", 1), else_=2)
        with database.read_session() as db:
            rows = db.execute(
                select(Item.id, Item.url)
                .where(Item.page_status == "pending", Item.url != "")
                .order_by(rank, Item.first_seen_at.desc(), Item.id.desc())
                .limit(limit)
            ).all()
        if not rows:
            return 0
        self.status.update(running=True, phase="pages", done=0, total=len(rows))
        captured = 0
        with ThreadPoolExecutor(max_workers=max(1, self.settings.fetch_workers)) as pool:
            futures = {pool.submit(self._fetch_page, url): item_id for item_id, url in rows}
            for future in as_completed(futures):
                item_id = futures[future]
                try:
                    allowed, result = future.result()
                    with database.write_session() as db:
                        if self._store_page(db, item_id, allowed, result):
                            captured += 1
                except Exception:  # noqa: BLE001
                    log.exception("Сбой сохранения копии для материала %s", item_id)
                self.status["done"] += 1
        return captured

    def _fetch_page(self, url: str):  # noqa: ANN202
        if not self.robots.allowed(url):
            return False, None
        return True, self.fetcher.fetch(url, accept=PAGE_ACCEPT, max_bytes=PAGE_MAX_BYTES)

    def _store_page(self, db, item_id: int, allowed: bool, result) -> bool:  # noqa: ANN001
        item = db.get(Item, item_id)
        if item is None or item.page_status != "pending":
            return False
        now = utcnow()
        item.page_checked_at = now
        if not allowed:
            item.page_status = "robots"
            return False
        if result.outcome != "ok" or not result.body:
            item.page_status = "failed"
            item.page_error = result.error or f"HTTP {result.status}"
            return False
        # после перенаправлений страница должна остаться на официальном домене
        final_host = (urlsplit(result.final_url or item.url).hostname or "").lower()
        if not host_matches(final_host.removeprefix("www."), item.institution.domains or []):
            item.page_status = "foreign_host"
            item.page_error = f"Перенаправление на сторонний домен: {final_host}"
            return False

        snapshot = save_snapshot(
            db, self.store, kind="page", body=result.body, url=item.url, final_url=result.final_url,
            fetched_at=result.started_at, http_status=result.status, content_type=result.content_type,
            headers=result.headers or {},
        )
        item.page_snapshot_id = snapshot.id
        ctype = (result.content_type or "").split(";")[0].strip().lower()
        if ctype not in _HTML_TYPES:
            item.page_status = "binary"
            return True
        item.page_status = "captured"
        # фрагмент из страницы нужен, только если лента не дала содержательного описания
        if len(item.excerpt or "") < PAGE_TEXT_MIN:
            text = page_text_of(item.source, result.body, result.content_type)
            if apply_page_text(item, text):
                taxonomy = get_taxonomy(self.settings.taxonomy_path)
                classify_item(item, item.source, item.institution, taxonomy)
                assess_reliability(item, item.source, None, item.version_snapshot or item.snapshot, now)
                if item.event_id:
                    event = db.get(Event, item.event_id)
                    if event is not None:
                        recompute_event(db, event, taxonomy, self.settings.preferred_languages, now)
        return True

    # ------------------------------------------------------------------ ИИ-аннотации (необязательно)

    def annotate(self, limit: int | None = None) -> int:
        """Готовит русские аннотации для карточек без них: сначала высокий приоритет, затем свежие."""
        settings = self.settings
        if settings.llm_provider != "anthropic" or self.llm_disabled:
            return 0
        limit = limit or settings.llm_per_run
        if limit <= 0:
            return 0
        if self._annotator is None:
            try:
                self._annotator = Annotator(settings.llm_model, use_fallbacks=settings.llm_fallbacks)
            except Exception as exc:  # noqa: BLE001 — нет SDK или учётных данных: работаем без аннотаций
                self.llm_disabled = str(exc) or type(exc).__name__
                log.warning("ИИ-аннотации отключены: %s", self.llm_disabled)
                return 0
        levels = {"high": ["high"], "medium": ["high", "medium"]}.get(settings.llm_min_priority, ["high", "medium", "low"])
        rank = case((Event.priority == "high", 0), (Event.priority == "medium", 1), else_=2)
        with database.read_session() as db:
            rows = db.execute(
                select(Item.id, Item.title, Item.excerpt, Item.language, Institution.name)
                .join(Event, Event.primary_item_id == Item.id)
                .join(Institution, Institution.id == Item.institution_id)
                .where(Item.annotation.is_(None), Item.language != "ru", Event.priority.in_(levels),
                       Event.review_status != "rejected")
                .order_by(rank, Event.event_time.desc())
                .limit(limit)
            ).all()
        if not rows:
            return 0
        self.status.update(running=True, phase="annotations", done=0, total=len(rows))
        done = 0
        for item_id, title, excerpt, language, institution in rows:
            try:
                result = self._annotator.annotate(title=title, excerpt=excerpt, institution=institution, language=language)
            except AnnotatorBusy as exc:
                log.info("ИИ-аннотации отложены до следующего прохода: %s", exc)
                break
            except AnnotatorUnavailable as exc:
                self.llm_disabled = str(exc)
                log.warning("ИИ-аннотации отключены: %s", exc)
                break
            except Exception:  # noqa: BLE001
                log.exception("Сбой подготовки аннотации для материала %s", item_id)
                break
            with database.write_session() as db:
                item = db.get(Item, item_id)
                if item is None:
                    continue
                item.annotation = result
                if item.event_id:
                    event = db.get(Event, item.event_id)
                    if event is not None:
                        recompute_event(db, event, get_taxonomy(settings.taxonomy_path), settings.preferred_languages)
            if result.get("status") == "ok":
                done += 1
            self.status["done"] += 1
        return done

    # ------------------------------------------------------------------ фоновый планировщик

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="cbmonitor-collector", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self.fetcher.close()

    def _loop(self) -> None:
        delay = 2.0
        while not self._stop.wait(delay):
            delay = float(self.settings.scheduler_tick_seconds)
            try:
                self.run_once(trigger="schedule")
            except Exception:  # noqa: BLE001
                log.exception("Сбой прохода планировщика")

