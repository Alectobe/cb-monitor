"""Чтение: фильтры ленты, фасеты, сериализация карточек и доказательств происхождения."""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable, Sequence

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from . import dedup
from .classify import Taxonomy
from .constants import (
    FOLLOWUP_STATES,
    INSTITUTION_KINDS,
    LANGUAGES,
    LINK_REASONS,
    PAGE_STATUSES,
    PRIORITIES,
    RELIABILITY,
    REVIEW_STATUSES,
    SOURCE_STATUSES,
)
from .models import (
    AuditLog,
    Collection,
    CollectionEvent,
    Comment,
    Event,
    EventTopic,
    Fetch,
    Institution,
    Item,
    Snapshot,
    Source,
)
from .timeutil import iso_utc, utcnow

LIST_EXCERPT = 420
QUIET_AFTER = timedelta(days=45)


@dataclass
class EventFilter:
    q: str = ""
    time_from: datetime | None = None
    time_to: datetime | None = None
    date_field: str = "event"  # event — по дате публикации, received — по дате получения
    priority: list[str] = field(default_factory=list)
    status: list[str] = field(default_factory=list)
    doc_type: list[str] = field(default_factory=list)
    topic: list[str] = field(default_factory=list)
    country: list[str] = field(default_factory=list)
    region: list[str] = field(default_factory=list)
    institution: list[int] = field(default_factory=list)
    reliability: list[str] = field(default_factory=list)
    language: list[str] = field(default_factory=list)
    followup: list[str] = field(default_factory=list)
    has_duplicates: bool = False
    changed: bool = False
    provenance_issues: bool = False
    collection: int | None = None
    ids: list[int] = field(default_factory=list)

    def describe(self, taxonomy: Taxonomy) -> dict[str, Any]:
        """Человекочитаемое описание критериев — для экспорта и журнала."""
        out: dict[str, Any] = {}
        if self.q:
            out["Поиск"] = self.q
        if self.time_from or self.time_to:
            basis = "получения" if self.date_field == "received" else "публикации"
            out[f"Период (по дате {basis})"] = f"{iso_utc(self.time_from) or '…'} — {iso_utc(self.time_to) or '…'}"
        if self.priority:
            out["Приоритет"] = ", ".join(PRIORITIES.get(x, x) for x in self.priority)
        if self.status:
            out["Статус проверки"] = ", ".join(REVIEW_STATUSES.get(x, x) for x in self.status)
        if self.doc_type:
            out["Тип документа"] = ", ".join(taxonomy.doc_type_label(x) for x in self.doc_type)
        if self.topic:
            out["Тема"] = ", ".join(taxonomy.topic_label(x) for x in self.topic)
        if self.country:
            out["Страна"] = ", ".join(self.country)
        if self.region:
            out["Регион"] = ", ".join(self.region)
        if self.institution:
            out["Институт (id)"] = ", ".join(str(x) for x in self.institution)
        if self.reliability:
            out["Надёжность"] = ", ".join(self.reliability)
        if self.language:
            out["Язык"] = ", ".join(self.language)
        if self.followup:
            out["Отметка о рассмотрении"] = ", ".join(FOLLOWUP_STATES.get(x, x) for x in self.followup)
        if self.has_duplicates:
            out["Только с несколькими источниками"] = "да"
        if self.changed:
            out["Изменено источником после проверки"] = "да"
        if self.provenance_issues:
            out["С замечаниями к происхождению"] = "да"
        if self.collection:
            out["Подборка (id)"] = self.collection
        if self.ids:
            out["Выбранные карточки"] = len(self.ids)
        return out


_FACET_COLUMNS = {
    "priority": Event.priority, "status": Event.review_status, "doc_type": Event.doc_type,
    "country": Event.country_code, "region": Event.region, "institution": Event.institution_id,
    "reliability": Event.reliability, "language": Event.language,
}
_PRIORITY_RANK = case((Event.priority == "high", 0), (Event.priority == "medium", 1), else_=2)
SORTS = {
    "time_desc": (Event.event_time.desc(), Event.id.desc()),
    "time_asc": (Event.event_time.asc(), Event.id.asc()),
    "received_desc": (Event.first_seen_at.desc(), Event.id.desc()),
    "priority": (_PRIORITY_RANK, Event.event_time.desc(), Event.id.desc()),
}


def conditions(f: EventFilter, exclude: str | None = None) -> list[Any]:
    conds: list[Any] = []
    for word in f.q.casefold().split()[:8]:
        conds.append(Event.search_text.contains(word, autoescape=True))
    column = Event.first_seen_at if f.date_field == "received" else Event.event_time
    if f.time_from:
        conds.append(column >= f.time_from)
    if f.time_to:
        conds.append(column < f.time_to)
    for name, col in _FACET_COLUMNS.items():
        values = getattr(f, name)
        if values and exclude != name:
            conds.append(col.in_(values))
    if f.topic and exclude != "topic":
        conds.append(Event.id.in_(
            select(EventTopic.event_id).where(EventTopic.code.in_(f.topic), EventTopic.removed.is_(False))))
    if f.followup:
        conds.append(Event.followup_state.in_(f.followup))
    if f.has_duplicates:
        conds.append(Event.item_count > 1)
    if f.changed:
        conds.append(Event.changed_after_review.is_(True))
    if f.provenance_issues:
        conds.append(Event.reliability_flags > 0)
    if f.collection:
        conds.append(Event.id.in_(
            select(CollectionEvent.event_id).where(CollectionEvent.collection_id == f.collection)))
    if f.ids:
        conds.append(Event.id.in_(f.ids))
    return conds


# ----------------------------------------------------------------------------- справочные представления


def institution_brief(inst: Institution) -> dict[str, Any]:
    return {
        "id": inst.id, "key": inst.key, "short": inst.short, "name": inst.name, "name_ru": inst.name_ru,
        "country_code": inst.country_code, "country": inst.country_ru, "region": inst.region,
        "kind": inst.kind, "kind_label": INSTITUTION_KINDS.get(inst.kind, inst.kind), "weight": inst.weight,
    }


def snapshot_brief(snap: Snapshot | None) -> dict[str, Any] | None:
    if snap is None:
        return None
    return {
        "id": snap.id, "sha256": snap.sha256, "kind": snap.kind, "bytes": snap.bytes,
        "fetched_at": iso_utc(snap.fetched_at), "content_type": snap.content_type, "url": snap.url,
        "final_url": snap.final_url, "http_status": snap.http_status, "headers": snap.headers or {},
        "file": snap.rel_path,
    }


def _followup_fields(event: Event, perms: frozenset[str]) -> dict[str, Any]:
    """Отметка о рассмотрении и решение отдаются только при наличии прав — иначе поля отсутствуют вовсе."""
    out: dict[str, Any] = {}
    if "followup:read" in perms:
        out["followup"] = {
            "state": event.followup_state, "label": FOLLOWUP_STATES.get(event.followup_state, event.followup_state),
            "note": event.followup_note, "by": event.followup_by, "at": iso_utc(event.followup_at),
        }
    if "decision:read" in perms:
        out["decision"] = {"text": event.decision_text, "by": event.decision_by, "at": iso_utc(event.decision_at)}
    return out


def _card(event: Event, inst: Institution, topics: Sequence[EventTopic], annotation: dict[str, Any] | None,
          taxonomy: Taxonomy, perms: frozenset[str], excerpt_limit: int | None) -> dict[str, Any]:
    excerpt = event.excerpt or ""
    if excerpt_limit and len(excerpt) > excerpt_limit:
        excerpt = excerpt[:excerpt_limit].rsplit(" ", 1)[0] + " …"
    card = {
        "id": event.id,
        "title": event.title,
        "title_ru": (annotation or {}).get("title_ru"),
        "excerpt": excerpt,
        "url": event.url,
        "published_at": iso_utc(event.published_at),
        "published_precision": event.published_precision,
        "published_local": event.published_local,
        "published_basis": event.published_basis,
        "event_time": iso_utc(event.event_time),
        "first_seen_at": iso_utc(event.first_seen_at),
        "institution": institution_brief(inst),
        "language": event.language,
        "languages": event.languages or [],
        "doc_type": {"code": event.doc_type, "label": taxonomy.doc_type_label(event.doc_type),
                     "short": taxonomy.doc_type_short(event.doc_type), "origin": event.doc_type_origin},
        "topics": [
            {"code": t.code, "label": taxonomy.topic_label(t.code), "short": taxonomy.topic_short(t.code), "origin": t.origin}
            for t in sorted(topics, key=lambda t: (-t.score, t.code)) if not t.removed
        ],
        "priority": {"level": event.priority, "label": PRIORITIES.get(event.priority, event.priority),
                     "origin": event.priority_origin, "score": event.priority_score, "auto": event.auto_priority},
        "reliability": {"class": event.reliability, "label": RELIABILITY.get(event.reliability, ""),
                        "flags": event.reliability_flags},
        "review": {
            "status": event.review_status, "label": REVIEW_STATUSES.get(event.review_status, event.review_status),
            "by": event.reviewed_by, "at": iso_utc(event.reviewed_at),
            "changed_after_review": bool(event.changed_after_review),
            "comment_count": event.comment_count or 0,
            "last_comment": ({"body": event.last_comment, "by": event.last_comment_by,
                              "at": iso_utc(event.last_comment_at)} if event.last_comment else None),
        },
        "item_count": event.item_count,
        "source_count": event.source_count,
    }
    card.update(_followup_fields(event, perms))
    return card


def cards(db: Session, events: Sequence[Event], taxonomy: Taxonomy, perms: frozenset[str],
          excerpt_limit: int | None = LIST_EXCERPT) -> list[dict[str, Any]]:
    if not events:
        return []
    ids = [e.id for e in events]
    institutions = {i.id: i for i in db.scalars(select(Institution))}
    topics: dict[int, list[EventTopic]] = {}
    for topic in db.scalars(select(EventTopic).where(EventTopic.event_id.in_(ids))):
        topics.setdefault(topic.event_id, []).append(topic)
    primary_ids = [e.primary_item_id for e in events if e.primary_item_id]
    annotations = dict(db.execute(
        select(Item.id, Item.annotation).where(Item.id.in_(primary_ids), Item.annotation.is_not(None))).all())
    return [
        _card(e, institutions[e.institution_id], topics.get(e.id, []), annotations.get(e.primary_item_id),
              taxonomy, perms, excerpt_limit)
        for e in events
    ]


def list_events(db: Session, f: EventFilter, sort: str, limit: int, offset: int, taxonomy: Taxonomy,
                perms: frozenset[str]) -> dict[str, Any]:
    conds = conditions(f)
    total = db.scalar(select(func.count()).select_from(Event).where(*conds)) or 0
    order = SORTS.get(sort, SORTS["time_desc"])
    rows = list(db.scalars(select(Event).where(*conds).order_by(*order).limit(limit).offset(offset)))
    return {"total": total, "offset": offset, "limit": limit, "items": cards(db, rows, taxonomy, perms)}


def facets(db: Session, f: EventFilter) -> dict[str, dict[str, int]]:
    """Счётчики по значениям фильтров: каждый считается при всех прочих активных фильтрах."""
    out: dict[str, dict[str, int]] = {}
    for name, column in _FACET_COLUMNS.items():
        rows = db.execute(select(column, func.count()).where(*conditions(f, exclude=name)).group_by(column)).all()
        out[name] = {str(k): c for k, c in rows}
    rows = db.execute(
        select(EventTopic.code, func.count(func.distinct(EventTopic.event_id)))
        .join(Event, Event.id == EventTopic.event_id)
        .where(EventTopic.removed.is_(False), *conditions(f, exclude="topic"))
        .group_by(EventTopic.code)
    ).all()
    out["topic"] = {k: c for k, c in rows}
    return out


# ----------------------------------------------------------------------------- подробная карточка


def _doc_type_basis_text(basis: dict[str, Any], origin: str) -> str:
    if origin == "analyst":
        return "Тип установлен аналитиком"
    kind = (basis or {}).get("kind")
    if kind == "source":
        return "Все материалы этой ленты относятся к данному типу (указано в реестре источников)"
    if kind == "url":
        return f"Раздел сайта в адресе страницы: {basis.get('pattern', '')}"
    if kind == "title":
        return f"Термин в заголовке: «{basis.get('term', '')}»"
    if kind == "source_default":
        return "Правила таксономии не сработали — использован тип по умолчанию для ленты"
    return "Правила таксономии не сработали"


def _fragment(source: str, start: Any, end: Any) -> str:
    if isinstance(start, int) and isinstance(end, int) and 0 <= start < end <= len(source):
        return source[start:end]
    return ""


def _merge_spans(spans: Iterable[tuple[int, int]]) -> list[list[int]]:
    merged: list[list[int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _item_detail(item: Item, primary_id: int | None, perms: frozenset[str]) -> dict[str, Any]:
    source = item.source
    fetch: Fetch | None = item.first_fetch
    version = item.version_snapshot if item.version_snapshot_id != item.snapshot_id else None
    return {
        "id": item.id,
        "is_primary": item.id == primary_id,
        "source": {"id": source.id, "key": source.key, "name": source.name, "tier": source.tier,
                   "tier_label": RELIABILITY.get(source.tier, ""), "origin": source.origin, "url": source.url,
                   "kind": source.kind},
        "institution": institution_brief(item.institution),
        "title": item.title,
        "url": item.url,
        "guid": item.guid,
        "language": item.language,
        "language_label": LANGUAGES.get(item.language, item.language),
        "language_basis": item.language_basis,
        "excerpt": item.excerpt,
        "excerpt_origin": item.excerpt_origin,
        "published_at": iso_utc(item.published_at),
        "published_raw": item.published_raw,
        "published_basis": item.published_basis,
        "published_precision": item.published_precision,
        "published_local": item.published_local,
        "first_seen_at": iso_utc(item.first_seen_at),
        "last_seen_at": iso_utc(item.last_seen_at),
        "is_backfill": item.is_backfill,
        "link": {"reason": item.link_reason, "label": LINK_REASONS.get(item.link_reason, item.link_reason),
                 "score": item.link_score, "detail": item.link_detail, "linked_item_id": item.linked_item_id},
        "reliability": {"class": item.reliability, "checks": item.reliability_checks or []},
        "evidence": {
            "fetch": ({
                "id": fetch.id, "started_at": iso_utc(fetch.started_at), "http_status": fetch.http_status,
                "url": fetch.url, "final_url": fetch.final_url, "duration_ms": fetch.duration_ms,
                "etag": fetch.etag, "last_modified": fetch.last_modified, "headers": fetch.headers or {},
                "trigger": fetch.trigger,
            } if fetch else None),
            "snapshot": snapshot_brief(item.snapshot),
            "version_snapshot": snapshot_brief(version),
            "raw_fragment": item.raw_fragment,
            "raw_fragment_sha256": item.raw_fragment_sha256,
            "raw_start": item.raw_start,
            "raw_end": item.raw_end,
            "page": {"status": item.page_status, "label": PAGE_STATUSES.get(item.page_status, item.page_status),
                     "error": item.page_error, "checked_at": iso_utc(item.page_checked_at),
                     "snapshot": snapshot_brief(item.page_snapshot)},
        },
        "revisions": [
            {"id": r.id, "replaced_at": iso_utc(r.replaced_at), "title": r.title, "summary": r.summary,
             "published_raw": r.published_raw, "snapshot_id": r.snapshot_id}
            for r in item.revisions
        ],
        "annotation": item.annotation,
    }


def audit_row(row: AuditLog) -> dict[str, Any]:
    import json

    try:
        payload = json.loads(row.payload or "{}")
    except ValueError:
        payload = {"raw": row.payload}
    return {"id": row.id, "ts": row.ts, "actor": row.actor, "role": row.actor_role, "action": row.action,
            "entity_type": row.entity_type, "entity_id": row.entity_id, "payload": payload, "hash": row.hash}


def related_events(db: Session, event: Event, limit: int = 5) -> list[dict[str, Any]]:
    """Похожие по заголовку карточки за ±3 дня — подсказка, а не склейка."""
    tokens = frozenset(dedup.title_tokens(event.title))
    if len(tokens) < 2:
        return []
    window = timedelta(days=3)
    rows = db.execute(
        select(Event.id, Event.title, Event.event_time, Event.institution_id, Event.priority)
        .where(Event.id != event.id, Event.event_time.between(event.event_time - window, event.event_time + window))
        .limit(3000)
    ).all()
    scored = []
    for row in rows:
        score = dedup.jaccard(tokens, frozenset(dedup.title_tokens(row.title)))
        if score >= 0.25:
            scored.append((score, row))
    scored.sort(key=lambda x: x[0], reverse=True)
    institutions = {i.id: i.short for i in db.scalars(select(Institution))}
    return [
        {"id": row.id, "title": row.title, "event_time": iso_utc(row.event_time), "priority": row.priority,
         "institution": institutions.get(row.institution_id, ""), "similarity": round(score, 2)}
        for score, row in scored[:limit]
    ]


def event_detail(db: Session, event: Event, taxonomy: Taxonomy, perms: frozenset[str],
                 full: bool = True) -> dict[str, Any]:
    """Подробная карточка. full=False — без похожих материалов и истории (для экспорта)."""
    inst = event.institution
    items = list(event.items)
    primary = next((i for i in items if i.id == event.primary_item_id), items[0] if items else None)
    detail = _card(event, inst, event.topics, primary.annotation if primary else None, taxonomy, perms, None)

    classification = (primary.classification if primary else None) or {}
    spans: dict[str, list[tuple[int, int]]] = {"title": [], "text": []}

    topic_rows = []
    for topic in sorted(event.topics, key=lambda t: (t.removed, -t.score, t.code)):
        basis = topic.basis or {}
        current = basis.get("item_id") == (primary.id if primary else None)
        matches = []
        for m in basis.get("matches", []) if current else []:
            source = event.title if m.get("field") == "title" else event.excerpt
            fragment = _fragment(source or "", m.get("start"), m.get("end"))
            if not fragment:
                continue
            matches.append({"term": m.get("term"), "field": m.get("field"), "fragment": fragment})
            if not topic.removed:
                spans["title" if m.get("field") == "title" else "text"].append((m["start"], m["end"]))
        topic_rows.append({
            "code": topic.code, "label": taxonomy.topic_label(topic.code), "origin": topic.origin,
            "removed": bool(topic.removed), "score": topic.score, "matches": matches,
            "hint": basis.get("hint"), "reason": basis.get("reason"),
            "updated_by": topic.updated_by, "updated_at": iso_utc(topic.updated_at),
        })

    reasons = []
    for reason in (classification.get("priority") or {}).get("reasons", []):
        entry = {"code": reason.get("code"), "label": reason.get("label"), "points": reason.get("points")}
        if reason.get("field"):
            source = event.title if reason["field"] == "title" else event.excerpt
            fragment = _fragment(source or "", reason.get("start"), reason.get("end"))
            if fragment:
                entry.update(term=reason.get("term"), field=reason["field"], fragment=fragment)
                spans["title" if reason["field"] == "title" else "text"].append((reason["start"], reason["end"]))
        reasons.append(entry)

    doc_basis = (classification.get("doc_type") or {}).get("basis") or {}
    annotation = (primary.annotation if primary else None) or {}
    detail["annotation"] = {
        key: annotation.get(key)
        for key in ("status", "title_ru", "summary_ru", "evidence_quote", "quote_verified", "model", "created_at", "error")
    } if annotation else None
    detail.update({
        "excerpt_origin": primary.excerpt_origin if primary else "none",
        "highlights": {"title": _merge_spans(spans["title"]), "text": _merge_spans(spans["text"])},
        "classification": {
            "taxonomy_version": classification.get("taxonomy_version"),
            "doc_type_basis": _doc_type_basis_text(doc_basis, event.doc_type_origin),
            "auto_doc_type": {"code": primary.doc_type, "label": taxonomy.doc_type_label(primary.doc_type)} if primary else None,
            "topics": topic_rows,
            "priority_reasons": reasons,
            "auto_priority": {"level": event.auto_priority, "label": PRIORITIES.get(event.auto_priority, ""),
                              "score": event.priority_score},
        },
        "reliability_checks": (primary.reliability_checks if primary else []) or [],
        "items": [_item_detail(i, event.primary_item_id, perms) for i in items],
        "comments": [
            {"id": c.id, "author": c.author_name, "body": c.body, "at": iso_utc(c.created_at)}
            for c in db.scalars(select(Comment).where(Comment.event_id == event.id).order_by(Comment.id))
        ],
        "collections": [
            {"id": c.id, "name": c.name}
            for c in db.scalars(
                select(Collection).join(CollectionEvent, CollectionEvent.collection_id == Collection.id)
                .where(CollectionEvent.event_id == event.id).order_by(Collection.name))
        ],
        "related": related_events(db, event) if full else [],
        "latency_seconds": None,
    })
    if (primary and event.published_at and event.published_precision == "datetime" and not primary.is_backfill
            and event.first_seen_at >= event.published_at):
        detail["latency_seconds"] = int((event.first_seen_at - event.published_at).total_seconds())
    if full and "history:read" in perms:
        rows = db.scalars(select(AuditLog).where(AuditLog.entity_type == "event", AuditLog.entity_id == event.id)
                          .order_by(AuditLog.id.desc()).limit(200))
        detail["history"] = [audit_row(r) for r in rows]
    return detail


# ----------------------------------------------------------------------------- источники и статистика


def source_health(source: Source, now: datetime) -> tuple[str, str]:
    """Состояние источника для мониторинга лент: (код, пояснение)."""
    if source.status != "approved":
        return source.status, SOURCE_STATUSES.get(source.status, source.status)
    if source.last_fetch_at is None:
        return "pending", "Ещё не опрашивался"
    if source.last_outcome == "blocked":
        return "blocked", "Источник отклоняет автоматические запросы"
    if source.consecutive_failures >= 3:
        return "failing", f"Не отвечает: {source.consecutive_failures} неудачных попыток подряд"
    if source.consecutive_failures >= 1:
        return "unstable", "Последняя попытка неудачна"
    last_new = source.last_new_item_at
    if last_new is not None and now - last_new > QUIET_AFTER:
        return "quiet", f"Нет новых материалов более {QUIET_AFTER.days} дней"
    return "ok", "Работает"


def source_row(source: Source, inst: Institution, now: datetime) -> dict[str, Any]:
    health, health_text = source_health(source, now)
    return {
        "id": source.id, "key": source.key, "name": source.name, "url": source.url, "kind": source.kind,
        "parser_config": source.parser_config,
        "institution": institution_brief(inst), "language": source.language,
        "doc_type": source.doc_type, "doc_type_default": source.doc_type_default,
        "topic_hints": source.topic_hints or {}, "tier": source.tier, "tier_label": RELIABILITY.get(source.tier, ""),
        "origin": source.origin, "poll_minutes": source.poll_minutes, "note": source.note,
        "status": source.status, "status_label": SOURCE_STATUSES.get(source.status, source.status),
        "status_note": source.status_note, "created_by": source.created_by, "created_at": iso_utc(source.created_at),
        "approved_by": source.approved_by, "approved_at": iso_utc(source.approved_at),
        "health": health, "health_text": health_text,
        "last_fetch_at": iso_utc(source.last_fetch_at), "last_success_at": iso_utc(source.last_success_at),
        "last_new_item_at": iso_utc(source.last_new_item_at), "last_http_status": source.last_http_status,
        "last_outcome": source.last_outcome, "last_error": source.last_error,
        "consecutive_failures": source.consecutive_failures, "next_due_at": iso_utc(source.next_due_at),
        "items_total": source.items_total or 0,
    }


def list_sources(db: Session) -> list[dict[str, Any]]:
    now = utcnow()
    institutions = {i.id: i for i in db.scalars(select(Institution))}
    rows = db.scalars(select(Source).order_by(Source.institution_id, Source.id))
    out = [source_row(s, institutions[s.institution_id], now) for s in rows]
    out.sort(key=lambda r: (r["institution"]["region"], r["institution"]["country"], r["institution"]["short"], r["id"]))
    return out


def fetch_row(fetch: Fetch) -> dict[str, Any]:
    return {
        "id": fetch.id, "started_at": iso_utc(fetch.started_at), "trigger": fetch.trigger,
        "outcome": fetch.outcome, "http_status": fetch.http_status, "duration_ms": fetch.duration_ms,
        "bytes": fetch.bytes, "sha256": fetch.sha256, "snapshot_id": fetch.snapshot_id,
        "items_seen": fetch.items_seen, "items_new": fetch.items_new, "items_updated": fetch.items_updated,
        "items_skipped_old": fetch.items_skipped_old, "error": fetch.error, "warning": fetch.parse_warning,
        "etag": fetch.etag, "last_modified": fetch.last_modified, "final_url": fetch.final_url,
    }


def stats(db: Session) -> dict[str, Any]:
    now = utcnow()
    day_ago = now - timedelta(hours=24)

    def count(*conds: Any) -> int:
        return db.scalar(select(func.count()).select_from(Event).where(*conds)) or 0

    health: dict[str, int] = {}
    for source in db.scalars(select(Source)):
        code, _ = source_health(source, now)
        health[code] = health.get(code, 0) + 1

    # своевременность: от публикации до получения, только для материалов, пришедших после первичного наполнения
    week_ago = now - timedelta(days=7)
    lags = [
        (seen - published).total_seconds() / 60
        for seen, published in db.execute(
            select(Item.first_seen_at, Item.published_at).where(
                Item.is_backfill.is_(False), Item.published_precision == "datetime",
                Item.published_at.is_not(None), Item.first_seen_at >= week_ago)
        ).all()
        if seen >= published
    ]
    return {
        "events_total": count(),
        "items_total": db.scalar(select(func.count()).select_from(Item)) or 0,
        "last_24h": count(Event.event_time >= day_ago),
        "unreviewed": count(Event.review_status == "new"),
        "high_unreviewed": count(Event.review_status == "new", Event.priority == "high"),
        "in_review": count(Event.review_status == "in_review"),
        "changed_after_review": count(Event.changed_after_review.is_(True)),
        "sources": health,
        "sources_total": sum(health.values()),
        "last_fetch_at": iso_utc(db.scalar(select(func.max(Source.last_fetch_at)))),
        "latency_median_minutes": round(statistics.median(lags), 1) if lags else None,
        "latency_sample": len(lags),
    }
