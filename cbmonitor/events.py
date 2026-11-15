"""Инфоповоды: выбор основного материала, пересчёт карточки, ручное объединение и выделение."""
from __future__ import annotations

from datetime import datetime
from typing import Sequence

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from .classify import Taxonomy
from .constants import TIER_RANK
from .models import CollectionEvent, Comment, Event, EventTopic, Institution, Item
from .timeutil import UTC, utcnow


class EventError(ValueError):
    pass


def choose_primary(items: Sequence[Item], preferred_langs: Sequence[str]) -> Item:
    """Основной материал карточки: первичный источник → официальный домен → предпочитаемый язык
    → самая ранняя публикация."""

    def rank(item: Item) -> tuple:
        lang = item.language or "und"
        lang_rank = preferred_langs.index(lang) if lang in preferred_langs else len(preferred_langs)
        return (
            TIER_RANK.get(item.source.tier, 9),
            0 if item.link_host_ok else 1,
            lang_rank,
            item.published_at or item.first_seen_at,
            item.id,
        )

    return min(items, key=rank)


def _event_time(item: Item, now: datetime) -> datetime:
    """Ключ хронологии карточки (см. timeutil.event_time)."""
    if item.published_at is None:
        return item.first_seen_at
    if item.published_precision == "date" and item.published_local:
        y, m, d = (int(x) for x in item.published_local[:10].split("-"))
        stamp = datetime(y, m, d, tzinfo=UTC)
    else:
        stamp = item.published_at
    # дата в будущем (анонс) не должна поднимать карточку над настоящими публикациями
    return min(stamp, item.first_seen_at)


def create_event(db: Session, item: Item, institution: Institution) -> Event:
    event = Event(
        institution_id=item.institution_id,
        country_code=institution.country_code,
        region=institution.region,
        event_time=item.published_at or item.first_seen_at,
        first_seen_at=item.first_seen_at,
        last_item_at=item.first_seen_at,
    )
    db.add(event)
    db.flush()
    item.event_id = event.id
    return event


def recompute_event(
    db: Session, event: Event, taxonomy: Taxonomy, preferred_langs: Sequence[str], now: datetime | None = None
) -> bool:
    """Пересобирает денормализованные поля карточки. Возвращает False, если карточка опустела и удалена."""
    now = now or utcnow()
    items = list(db.scalars(select(Item).where(Item.event_id == event.id).order_by(Item.id)))
    if not items:
        db.execute(delete(EventTopic).where(EventTopic.event_id == event.id))
        db.execute(delete(CollectionEvent).where(CollectionEvent.event_id == event.id))
        db.delete(event)
        return False

    primary = choose_primary(items, preferred_langs)
    inst = primary.institution
    dated = primary if primary.published_at else next((i for i in items if i.published_at), primary)

    event.primary_item_id = primary.id
    event.institution_id = inst.id
    event.country_code = inst.country_code
    event.region = inst.region
    event.title = primary.title
    event.excerpt = primary.excerpt
    event.url = primary.url
    event.language = primary.language or "und"
    event.languages = sorted({i.language or "und" for i in items})
    event.published_at = dated.published_at
    event.published_precision = dated.published_precision if dated.published_at else "none"
    event.published_local = dated.published_local if dated.published_at else None
    event.published_basis = dated.published_basis if dated.published_at else None
    event.event_time = _event_time(dated, now)
    event.first_seen_at = min(i.first_seen_at for i in items)
    event.last_item_at = max(i.first_seen_at for i in items)
    event.item_count = len(items)
    event.source_count = len({i.source_id for i in items})

    if event.doc_type_origin != "analyst":
        event.doc_type = primary.doc_type
    event.auto_priority = primary.priority
    event.priority_score = primary.priority_score
    if event.priority_origin != "analyst":
        event.priority = primary.priority
    event.reliability = primary.reliability
    event.reliability_flags = sum(
        1 for c in (primary.reliability_checks or []) if c.get("counts") and not c.get("ok")
    )

    annotation = primary.annotation or {}
    parts = [event.title, event.excerpt, inst.name, inst.name_ru, inst.short,
             annotation.get("title_ru") or "", annotation.get("summary_ru") or ""]
    parts += [i.title for i in items if i.id != primary.id and i.title != primary.title]
    event.search_text = " ".join(p for p in parts if p).casefold()

    _sync_auto_topics(event, primary)
    event.updated_at = now
    return True


def _sync_auto_topics(event: Event, primary: Item) -> None:
    """Автоматические темы берутся с основного материала; правки аналитика не затрагиваются."""
    existing = {t.code: t for t in event.topics}
    auto = {t["code"]: t for t in (primary.classification or {}).get("topics", [])}
    for code, topic in auto.items():
        basis = {"item_id": primary.id, "matches": topic.get("matches", [])}
        if topic.get("hint"):
            basis["hint"] = topic["hint"]
        row = existing.get(code)
        if row is None:
            event.topics.append(EventTopic(code=code, origin="auto", score=topic.get("score", 0.0), basis=basis))
        elif row.origin == "auto":
            row.score = topic.get("score", 0.0)
            row.basis = basis
    for code, row in existing.items():
        if row.origin == "auto" and code not in auto:
            event.topics.remove(row)


# ----------------------------------------------------------------------------- ручные операции


def split_item(db: Session, item: Item, taxonomy: Taxonomy, preferred_langs: Sequence[str]) -> Event:
    """Выделяет материал из карточки в самостоятельный инфоповод (отмена автоматической склейки)."""
    old_event = db.get(Event, item.event_id) if item.event_id else None
    if old_event is None:
        raise EventError("Материал не привязан к карточке")
    siblings = db.scalar(select(Item.id).where(Item.event_id == old_event.id, Item.id != item.id).limit(1))
    if siblings is None:
        raise EventError("В карточке один материал — выделять нечего")
    new_event = create_event(db, item, item.institution)
    item.link_reason = "split"
    item.link_score = 1.0
    item.link_detail = "Выделено аналитиком из карточки №%d" % old_event.id
    item.linked_item_id = None
    item.no_auto_merge = True
    db.flush()
    recompute_event(db, new_event, taxonomy, preferred_langs)
    recompute_event(db, old_event, taxonomy, preferred_langs)
    return new_event


def merge_events(db: Session, source: Event, target: Event, taxonomy: Taxonomy,
                 preferred_langs: Sequence[str]) -> Event:
    """Объединяет карточку ``source`` с ``target``: материалы, комментарии и подборки переносятся."""
    if source.id == target.id:
        raise EventError("Нельзя объединить карточку саму с собой")
    for item in list(db.scalars(select(Item).where(Item.event_id == source.id))):
        item.event_id = target.id
        item.link_reason = "manual"
        item.link_score = 1.0
        item.link_detail = "Объединено аналитиком с карточкой №%d" % target.id
        item.linked_item_id = target.primary_item_id
    db.execute(update(Comment).where(Comment.event_id == source.id).values(event_id=target.id))

    target_collections = set(db.scalars(select(CollectionEvent.collection_id).where(CollectionEvent.event_id == target.id)))
    for link in list(db.scalars(select(CollectionEvent).where(CollectionEvent.event_id == source.id))):
        if link.collection_id in target_collections:
            db.delete(link)
        else:
            db.add(CollectionEvent(collection_id=link.collection_id, event_id=target.id,
                                   added_by=link.added_by, added_at=link.added_at))
            db.delete(link)

    target_codes = {t.code for t in target.topics}
    for topic in list(source.topics):
        if topic.origin == "analyst" and not topic.removed and topic.code not in target_codes:
            target.topics.append(EventTopic(code=topic.code, origin="analyst", score=topic.score,
                                            basis=topic.basis, updated_by=topic.updated_by,
                                            updated_at=topic.updated_at))
    db.flush()
    db.execute(delete(EventTopic).where(EventTopic.event_id == source.id))
    db.expire(source, ["topics"])
    db.delete(source)
    db.flush()

    comments = list(db.scalars(select(Comment).where(Comment.event_id == target.id).order_by(Comment.id)))
    target.comment_count = len(comments)
    if comments:
        target.last_comment = comments[-1].body
        target.last_comment_by = comments[-1].author_name
        target.last_comment_at = comments[-1].created_at
    recompute_event(db, target, taxonomy, preferred_langs)
    return target
