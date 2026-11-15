"""Конвейер загрузки: ответ источника → снимок → материалы → инфоповоды.

Одна лента обрабатывается в одной транзакции. Сырой снимок сохраняется, если в ответе есть
хотя бы один новый или изменённый материал (и при первом обращении к источнику): для каждого
материала есть файл, в котором он впервые зафиксирован.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import dedup
from .classify import Taxonomy
from .config import Settings
from .constants import RELIABILITY
from .events import create_event, recompute_event
from .evidence import SnapshotStore, save_snapshot, sha256_hex
from .feeds import ParsedFeed, RawEntry, parse_feed
from .fetcher import FetchResult
from .htmllist import extract_page_text, parse_listing, validate_config
from .models import Event, Fetch, Institution, Item, ItemRevision, Snapshot, Source
from .normalize import CanonicalUrl, canonicalize_url, clean_text, clean_title, detect_language, host_matches, make_excerpt
from .pagetext import extract_main_text
from .timeutil import ParsedDate, date_from_url, parse_datetime, utcnow

EXCERPT_LIMIT = 2000
SUMMARY_LIMIT = 20000
FUTURE_TOLERANCE = timedelta(hours=36)
PAGE_TEXT_MIN = 200  # короче — на странице нет содержательного текста (например, только ссылка на файл)


@dataclass
class IngestContext:
    settings: Settings
    taxonomy: Taxonomy
    store: SnapshotStore
    aliases: dedup.AliasIndex


@dataclass
class Entry:
    """Нормализованная запись ленты."""

    guid: str
    title: str
    summary: str
    excerpt: str
    link: CanonicalUrl | None
    parsed: ParsedDate | None
    published_raw: str | None
    language: str
    language_basis: str
    categories: list[str]
    content_hash: str
    title_key: str
    raw: RawEntry


# ----------------------------------------------------------------------------- нормализация


def parse_source(source: Source, body: bytes, content_type: str | None, today: date | None = None) -> ParsedFeed:
    """Разбирает ответ источника по его виду: лента RSS/Atom либо HTML-страница со списком.

    ``today`` — дата получения ответа: по ней подбирается год для списков, где указаны только день и месяц.
    """
    if source.kind == "html":
        try:
            config = validate_config(source.parser_config)
        except ValueError as exc:
            return ParsedFeed(ok=False, error=f"Некорректные правила разбора страницы: {exc}")
        return parse_listing(body, content_type, config, today=today)
    return parse_feed(body, content_type)


def normalize_entry(raw: RawEntry, source: Source, inst: Institution, feed: ParsedFeed, base_url: str) -> Entry | None:
    title = clean_title(raw.title)
    summary = clean_text(raw.summary_html)[:SUMMARY_LIMIT]
    if not title and not summary:
        return None
    if not title:
        title = make_excerpt(summary, 160)
    if " ".join(summary.split()).casefold() == title.casefold():
        summary = ""  # лента продублировала заголовок в описании
    link = canonicalize_url(raw.link, base=base_url)
    published_raw = (raw.published_raw or "").strip() or None
    parsed = parse_datetime(raw.published_iso or published_raw, inst.timezone)
    if parsed is not None and raw.published_basis:
        parsed = replace(parsed, basis=raw.published_basis)  # дата источника неполна, например без года
    if parsed is None and link is not None:
        parsed = date_from_url(link.url, inst.timezone)
    language, basis = detect_language(f"{title}. {summary}", feed.language, source.language)

    guid = (raw.guid or "").strip() or (link.key if link else "")
    if not guid:
        guid = "sha256:" + hashlib.sha256(f"{title}|{published_raw or ''}".encode("utf-8")).hexdigest()
    if len(guid) > 500:
        guid = "sha256:" + hashlib.sha256(guid.encode("utf-8")).hexdigest()

    return Entry(
        guid=guid, title=title, summary=summary, excerpt=make_excerpt(summary, EXCERPT_LIMIT), link=link,
        parsed=parsed, published_raw=published_raw[:255] if published_raw else None,
        language=language, language_basis=basis, categories=raw.categories,
        content_hash=dedup.content_hash(title, summary), title_key=dedup.title_key(title), raw=raw,
    )


def classify_item(item: Item, source: Source, inst: Institution, taxonomy: Taxonomy) -> None:
    result = taxonomy.classify(
        item.title, item.excerpt, item.url,
        source_doc_type=source.doc_type, source_doc_type_default=source.doc_type_default,
        topic_hints=source.topic_hints or {}, institution_weight=inst.weight,
    )
    item.classification = result
    item.doc_type = result["doc_type"]["code"]
    item.priority = result["priority"]["level"]
    item.priority_score = result["priority"]["score"]


def assess_reliability(item: Item, source: Source, final_url: str | None, snapshot: Snapshot | None,
                       now: datetime) -> None:
    """Оценка надёжности: класс источника из реестра + проверки происхождения конкретного материала."""
    https = (final_url or source.url).lower().startswith("https://")
    host = ""
    if item.url:
        canon = canonicalize_url(item.url)
        host = canon.host if canon else ""
    future = bool(item.published_at and item.published_at > now + FUTURE_TOLERANCE)
    # источник без RSS — страница сайта со списком публикаций: называем её в проверках своим именем
    page = source.kind == "html"
    where, inside = ("Страница со списком", "на странице со списком") if page else ("Лента", "в ленте")

    if not item.url:
        link_text = f"Ссылка на первоисточник {inside} отсутствует"
    elif item.link_host_ok:
        link_text = f"Ссылка ведёт на официальный домен института: {host}"
    else:
        link_text = f"Ссылка ведёт на домен вне реестра официальных: {host}"

    inferred = item.published_basis == "inferred_from_url"
    if item.published_at is None:
        date_text = "Источник не указал дату публикации — в хронологии используется время получения"
    elif inferred:
        date_text = f"{inside.capitalize()} нет корректной даты — дата взята из адреса страницы"
    elif future:
        date_text = f"Дата {inside} относится к будущему — вероятно, анонс события"
    elif item.published_basis == "inferred_year":
        date_text = "Источник указал только день и месяц — год определён по дате получения"
    elif item.published_basis.startswith("assumed_tz"):
        date_text = "Дата указана без часового пояса — применён пояс института из реестра"
    else:
        date_text = "Дата публикации указана источником с часовым поясом"

    item.reliability = source.tier
    item.reliability_checks = [
        {"code": "source_class", "ok": True, "counts": False,
         "text": f"Класс источника {source.tier}: {RELIABILITY.get(source.tier, '')}"},
        {"code": "transport", "ok": https, "counts": True,
         "text": f"{where} получена по HTTPS с проверкой сертификата" if https
         else f"{where} получена по незащищённому HTTP"},
        {"code": "link_domain", "ok": bool(item.url) and item.link_host_ok, "counts": True, "text": link_text},
        {"code": "date", "ok": item.published_at is not None and not future and not inferred, "counts": True,
         "text": date_text},
        {"code": "snapshot", "ok": snapshot is not None, "counts": True,
         "text": f"Сырой ответ источника сохранён, sha256 {snapshot.sha256[:16]}…" if snapshot
         else "Сырой ответ источника не сохранён"},
        {"code": "raw_fragment", "ok": bool(item.raw_fragment), "counts": False,
         "text": ("Элемент списка сохранён дословно и сверяется со снимком страницы" if page
                  else "Запись ленты сохранена дословно и сверяется со снимком") if item.raw_fragment
         else "Дословный фрагмент записи не выделен (нестандартная разметка ленты)"},
    ]


# ----------------------------------------------------------------------------- состояние источника


def _schedule_next(source: Source, now: datetime, settings: Settings) -> None:
    minutes = source.poll_minutes or settings.default_poll_minutes
    backoff = min(2 ** source.consecutive_failures, 16) if source.consecutive_failures else 1
    source.next_due_at = now + timedelta(minutes=minutes * backoff)


def _mark_success(source: Source, now: datetime, outcome: str, result: FetchResult, settings: Settings) -> None:
    source.last_outcome = outcome
    source.last_success_at = now
    source.last_error = None
    source.consecutive_failures = 0
    if result.etag:
        source.etag = result.etag[:512]
    if result.last_modified:
        source.last_modified = result.last_modified[:128]
    _schedule_next(source, now, settings)


def _mark_failure(source: Source, now: datetime, outcome: str, error: str | None, settings: Settings) -> None:
    source.last_outcome = outcome
    source.last_error = error
    source.consecutive_failures += 1
    _schedule_next(source, now, settings)


def _load_existing(db: Session, source_id: int, guids: list[str]) -> dict[str, Item]:
    found: dict[str, Item] = {}
    for i in range(0, len(guids), 400):
        chunk = guids[i:i + 400]
        for item in db.scalars(select(Item).where(Item.source_id == source_id, Item.guid.in_(chunk))):
            found[item.guid] = item
    return found


def _page_status(entry: Entry, link_ok: bool, now: datetime, settings: Settings) -> str:
    if not settings.page_capture_enabled or entry.link is None:
        return "skipped"
    if not link_ok:
        return "foreign_host"
    if entry.parsed and entry.parsed.utc < now - timedelta(days=settings.page_capture_max_age_days):
        return "skipped"
    return "pending"


def _set_fragment(item: Item, raw: RawEntry) -> None:
    item.raw_fragment = raw.raw_fragment
    item.raw_start = raw.raw_start
    item.raw_end = raw.raw_end
    item.raw_fragment_sha256 = (
        hashlib.sha256(raw.raw_fragment.encode("utf-8")).hexdigest() if raw.raw_fragment else None
    )


# ----------------------------------------------------------------------------- основной шаг


def ingest_feed(db: Session, source: Source, result: FetchResult, ctx: IngestContext,
                trigger: str = "schedule", now: datetime | None = None) -> Fetch:
    """Обрабатывает один ответ источника. Вызывается внутри пишущей транзакции."""
    now = now or utcnow()
    settings = ctx.settings
    inst = source.institution
    fetch = Fetch(
        source_id=source.id, url=result.url, final_url=result.final_url, trigger=trigger,
        started_at=result.started_at, duration_ms=result.duration_ms, http_status=result.status,
        outcome=result.outcome, error=result.error, etag=(result.etag or None) and result.etag[:512],
        last_modified=(result.last_modified or None) and result.last_modified[:128],
        content_type=(result.content_type or None) and result.content_type[:255],
        bytes=len(result.body or b""), headers=result.headers or {},
    )
    db.add(fetch)
    first_success = source.last_success_at is None
    source.last_fetch_at = now
    source.last_http_status = result.status

    if result.outcome == "not_modified":
        _mark_success(source, now, "not_modified", result, settings)
        db.flush()
        return fetch
    if result.outcome != "ok" or result.body is None:
        _mark_failure(source, now, result.outcome, result.error, settings)
        db.flush()
        return fetch

    body = result.body
    sha = sha256_hex(body)
    fetch.sha256 = sha
    if source.last_sha256 == sha:
        fetch.outcome = "unchanged"
        _mark_success(source, now, "unchanged", result, settings)
        db.flush()
        return fetch

    feed = parse_source(source, body, result.content_type, today=now.date())
    if not feed.ok:
        fetch.outcome = "error"
        fetch.error = feed.error
        _mark_failure(source, now, "error", feed.error, settings)
        db.flush()
        return fetch
    fetch.parse_warning = feed.warning

    base_url = result.final_url or source.url
    entries: list[Entry] = []
    seen: set[str] = set()
    for raw in feed.entries:
        entry = normalize_entry(raw, source, inst, feed, base_url)
        if entry is None or entry.guid in seen:
            continue
        seen.add(entry.guid)
        entries.append(entry)
    fetch.items_seen = len(entries)

    existing = _load_existing(db, source.id, [e.guid for e in entries])
    cutoff = now - timedelta(days=settings.max_item_age_days)
    fresh: list[Entry] = []
    changed: list[tuple[Item, Entry]] = []
    for entry in entries:
        item = existing.get(entry.guid)
        if item is None:
            if entry.parsed and entry.parsed.utc < cutoff:
                fetch.items_skipped_old += 1
            else:
                fresh.append(entry)
        else:
            item.last_seen_at = now
            if item.content_hash != entry.content_hash:
                changed.append((item, entry))

    snapshot: Snapshot | None = None
    if fresh or changed or first_success:
        snapshot = save_snapshot(
            db, ctx.store, kind="feed", body=body, url=result.url, final_url=result.final_url,
            fetched_at=result.started_at, http_status=result.status, content_type=result.content_type,
            headers=result.headers or {}, ext=".html" if source.kind == "html" else ".xml",
        )
        fetch.snapshot_id = snapshot.id
    db.flush()

    touched: dict[int, Event] = {}
    alone: list[Item] = []  # материалы порции, открывшие новую карточку

    for entry in reversed(fresh):  # от старых к новым: идентификаторы растут по хронологии
        link_ok = bool(entry.link) and host_matches(entry.link.host, inst.domains or [])
        item = Item(
            source_id=source.id, institution_id=inst.id, guid=entry.guid,
            url=entry.link.url if entry.link else "",
            url_key=entry.link.key if entry.link else "",
            url_lang_key=entry.link.lang_key if entry.link else "",
            link_host_ok=link_ok,
            title=entry.title, summary=entry.summary, excerpt=entry.excerpt,
            excerpt_origin="feed" if entry.excerpt else "none", categories=entry.categories,
            language=entry.language, language_basis=entry.language_basis,
            published_at=entry.parsed.utc if entry.parsed else None,
            published_raw=entry.published_raw,
            published_basis=entry.parsed.basis if entry.parsed else "missing",
            published_precision=entry.parsed.precision if entry.parsed else "none",
            published_local=entry.parsed.local_iso if entry.parsed else None,
            first_seen_at=now, last_seen_at=now, is_backfill=first_success,
            first_fetch_id=fetch.id, snapshot_id=snapshot.id if snapshot else None,
            version_snapshot_id=snapshot.id if snapshot else None,
            content_hash=entry.content_hash, title_key=entry.title_key,
            page_status=_page_status(entry, link_ok, now, settings),
        )
        _set_fragment(item, entry.raw)
        item.source = source
        item.institution = inst
        classify_item(item, source, inst, ctx.taxonomy)
        assess_reliability(item, source, result.final_url, snapshot, now)
        db.add(item)
        db.flush()

        match = dedup.find_match(db, item, source, ctx.aliases)
        if match is not None:
            event = touched.get(match.event_id) or db.get(Event, match.event_id)
            item.event_id = event.id
            item.link_reason, item.link_score = match.reason, match.score
            item.link_detail, item.linked_item_id = match.detail, match.item_id
            if event.reviewed_at is not None:
                event.changed_after_review = True
        else:
            event = create_event(db, item, inst)
            alone.append(item)
        touched[event.id] = event
        fetch.items_new += 1
        db.flush()

    # Одновременные переводы ищем, когда вся порция уже в базе: результат не зависит от порядка записей.
    for item in alone:
        match = dedup.find_translation(db, item, source)
        if match is None:
            continue
        own = touched.pop(item.event_id)
        target = touched.get(match.event_id) or db.get(Event, match.event_id)
        item.event_id = target.id
        item.link_reason, item.link_score = match.reason, match.score
        item.link_detail, item.linked_item_id = match.detail, match.item_id
        db.flush()
        db.expire(own, ["items", "topics"])
        db.delete(own)
        if target.reviewed_at is not None:
            target.changed_after_review = True
        touched[target.id] = target
        db.flush()

    for item, entry in changed:
        db.add(ItemRevision(
            item_id=item.id, replaced_at=now, snapshot_id=item.version_snapshot_id or item.snapshot_id,
            title=item.title, summary=item.summary, published_raw=item.published_raw,
            content_hash=item.content_hash, raw_fragment=item.raw_fragment,
        ))
        item.title, item.summary = entry.title, entry.summary
        if item.excerpt_origin != "page":
            item.excerpt = entry.excerpt
            item.excerpt_origin = "feed" if entry.excerpt else "none"
        item.content_hash, item.title_key = entry.content_hash, entry.title_key
        item.version_snapshot_id = snapshot.id if snapshot else item.version_snapshot_id
        _set_fragment(item, entry.raw)
        item.revision_count += 1
        classify_item(item, source, inst, ctx.taxonomy)
        assess_reliability(item, source, result.final_url, snapshot or item.snapshot, now)
        fetch.items_updated += 1
        if item.event_id:
            event = touched.get(item.event_id) or db.get(Event, item.event_id)
            if event is not None:
                if event.reviewed_at is not None:
                    event.changed_after_review = True
                touched[event.id] = event

    db.flush()
    for event in touched.values():
        recompute_event(db, event, ctx.taxonomy, settings.preferred_languages, now)

    source.last_sha256 = sha
    source.items_total = (source.items_total or 0) + fetch.items_new
    if fetch.items_new:
        source.last_new_item_at = now
    _mark_success(source, now, "ok", result, settings)
    db.flush()
    return fetch


def page_text_of(source: Source, body: bytes, content_type: str | None) -> str:
    """Текст публикации с её страницы: из блока, заданного правилом page_text источника, иначе автоматически."""
    if source.kind == "html" and source.parser_config:
        try:
            scoped = extract_page_text(body, content_type, validate_config(source.parser_config))
        except ValueError:
            scoped = None
        if scoped is not None:
            return scoped
    return extract_main_text(body, content_type)


def apply_page_text(item: Item, text: str) -> bool:
    """Делает текст со страницы первоисточника хранимым фрагментом, если источник не дал своего описания.

    Возвращает True, если фрагмент изменился. Описание из ленты или списка (от 200 знаков) не заменяется.
    """
    own = make_excerpt(item.summary or "", EXCERPT_LIMIT)
    if len(own) >= PAGE_TEXT_MIN:
        excerpt, origin = own, "feed"
    elif len(text) >= PAGE_TEXT_MIN:
        excerpt, origin = make_excerpt(text, EXCERPT_LIMIT), "page"
    else:
        excerpt, origin = own, "feed" if own else "none"
    if (item.excerpt or "", item.excerpt_origin) == (excerpt, origin):
        return False
    item.excerpt, item.excerpt_origin = excerpt, origin
    return True


def reextract_page_texts(db: Session, store: SnapshotStore) -> dict[str, int]:
    """Заново выделяет хранимые фрагменты из сохранённых копий страниц.

    Нужно после правки правила page_text или алгоритма выделения текста: сами копии не меняются,
    фрагмент выводится из них повторно. Классификацию после этого обновляет reclassify_all.
    """
    pages = changed = missing = 0
    stmt = select(Item).where(Item.page_status == "captured", Item.page_snapshot_id.is_not(None))
    for item in db.scalars(stmt):
        snapshot = item.page_snapshot
        try:
            body = store.read(snapshot.rel_path)
        except (OSError, ValueError):
            missing += 1
            continue
        pages += 1
        if apply_page_text(item, page_text_of(item.source, body, snapshot.content_type)):
            changed += 1
    db.flush()
    return {"pages": pages, "pages_changed": changed, "pages_missing": missing}


def reclassify_all(db: Session, taxonomy: Taxonomy, settings: Settings) -> dict[str, Any]:
    """Переприменяет таксономию ко всем материалам (после правки taxonomy.yaml)."""
    count = 0
    changed_events: set[int] = set()
    for item in db.scalars(select(Item)):
        classify_item(item, item.source, item.institution, taxonomy)
        count += 1
        if item.event_id:
            changed_events.add(item.event_id)
    db.flush()
    for event_id in changed_events:
        event = db.get(Event, event_id)
        if event is not None:
            recompute_event(db, event, taxonomy, settings.preferred_languages)
    return {"items": count, "events": len(changed_events), "taxonomy_version": taxonomy.version}
