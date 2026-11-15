"""Операции аналитика, руководителя и администратора.

Каждая изменяющая операция пишет запись в журнал аудита в той же транзакции. Права проверяет
слой API; здесь — содержательные правила (что обязательно, что с чем несовместимо).

Инструмент ничего не решает сам: статус проверки, приоритет «вручную», отметку о рассмотрении
и решение устанавливает только человек.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import Any, Sequence

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import audit, auth, events
from .classify import Taxonomy
from .config import Settings
from .constants import PRIORITIES, REVIEW_STATUSES
from .htmllist import validate_config
from .models import Collection, CollectionEvent, Comment, Event, EventTopic, Institution, Item, Source, User
from .registry import RegistryError, validate_source_url
from .timeutil import utcnow

MAX_COMMENT = 5000
MAX_NOTE = 2000


class ServiceError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def actor_label(user: User) -> str:
    return f"{user.display_name} ({user.username})"


def _log(db: Session, user: User, action: str, entity_type: str, entity_id: int | None,
         payload: dict[str, Any] | None = None) -> None:
    audit.append(db, actor=actor_label(user), role=user.role, action=action, entity_type=entity_type,
                 entity_id=entity_id, payload=payload)


def _text(value: str | None, limit: int, what: str, required: bool = False) -> str:
    text = (value or "").strip()
    if required and not text:
        raise ServiceError(f"Заполните поле: {what}")
    if len(text) > limit:
        raise ServiceError(f"Поле «{what}» длиннее {limit} символов")
    return text


def get_event(db: Session, event_id: int) -> Event:
    event = db.get(Event, event_id)
    if event is None:
        raise ServiceError("Карточка не найдена", 404)
    return event


# ----------------------------------------------------------------------------- проверка


def add_comment(db: Session, event: Event, user: User, body: str) -> Comment:
    body = _text(body, MAX_COMMENT, "комментарий", required=True)
    now = utcnow()
    comment = Comment(event_id=event.id, author_id=user.id, author_name=user.display_name, body=body, created_at=now)
    db.add(comment)
    db.flush()
    event.comment_count = (event.comment_count or 0) + 1
    event.last_comment, event.last_comment_by, event.last_comment_at = body, user.display_name, now
    event.updated_at = now
    _log(db, user, "review.comment", "event", event.id, {"comment_id": comment.id, "body": body})
    return comment


def set_review_status(db: Session, event: Event, user: User, status: str, comment: str | None = None) -> None:
    if status not in REVIEW_STATUSES:
        raise ServiceError("Неизвестный статус проверки")
    comment = _text(comment, MAX_COMMENT, "комментарий")
    if status == "rejected" and not comment:
        raise ServiceError("При отклонении укажите причину в комментарии")
    now = utcnow()
    previous = event.review_status
    acknowledged = bool(event.changed_after_review)
    event.review_status = status
    event.reviewed_by, event.reviewed_at = user.display_name, now
    event.changed_after_review = False
    event.updated_at = now
    payload: dict[str, Any] = {"from": previous, "to": status, "title": event.title[:200]}
    if acknowledged:
        payload["acknowledged_source_changes"] = True
    _log(db, user, "review.status", "event", event.id, payload)
    if comment:
        add_comment(db, event, user, comment)


def set_priority(db: Session, event: Event, user: User, level: str | None, reason: str | None) -> None:
    """level=None возвращает автоматическую оценку."""
    if level is not None and level not in PRIORITIES:
        raise ServiceError("Неизвестный уровень приоритета")
    reason = _text(reason, MAX_NOTE, "основание", required=level is not None)
    before = {"level": event.priority, "origin": event.priority_origin}
    if level is None:
        event.priority, event.priority_origin = event.auto_priority, "auto"
    else:
        event.priority, event.priority_origin = level, "analyst"
    event.updated_at = utcnow()
    _log(db, user, "review.priority", "event", event.id,
         {"from": before, "to": {"level": event.priority, "origin": event.priority_origin}, "reason": reason})


def set_doc_type(db: Session, event: Event, user: User, code: str | None, reason: str | None,
                 taxonomy: Taxonomy) -> None:
    if code is not None and code not in taxonomy.doc_types:
        raise ServiceError("Неизвестный тип документа")
    reason = _text(reason, MAX_NOTE, "основание", required=code is not None)
    before = {"code": event.doc_type, "origin": event.doc_type_origin}
    if code is None:
        primary = db.get(Item, event.primary_item_id) if event.primary_item_id else None
        event.doc_type = primary.doc_type if primary else "other"
        event.doc_type_origin = "auto"
    else:
        event.doc_type, event.doc_type_origin = code, "analyst"
    event.updated_at = utcnow()
    _log(db, user, "review.doc_type", "event", event.id,
         {"from": before, "to": {"code": event.doc_type, "origin": event.doc_type_origin}, "reason": reason})


def set_topics(db: Session, event: Event, user: User, add: Sequence[str], remove: Sequence[str],
               reason: str | None, taxonomy: Taxonomy) -> None:
    add, remove = list(dict.fromkeys(add)), list(dict.fromkeys(remove))
    unknown = [c for c in add + remove if c not in taxonomy.topics]
    if unknown:
        raise ServiceError("Неизвестные темы: " + ", ".join(unknown))
    if not add and not remove:
        raise ServiceError("Не указано, какие темы добавить или снять")
    reason = _text(reason, MAX_NOTE, "основание", required=True)
    now = utcnow()
    existing = {t.code: t for t in event.topics}
    added, removed = [], []
    for code in add:
        row = existing.get(code)
        if row is None:
            event.topics.append(EventTopic(code=code, origin="analyst", score=0.0, basis={"reason": reason},
                                           updated_by=user.display_name, updated_at=now))
            added.append(code)
        elif row.removed:
            row.removed, row.updated_by, row.updated_at = False, user.display_name, now
            added.append(code)
    for code in remove:
        row = existing.get(code)
        if row is None or row.removed:
            continue
        if row.origin == "analyst":
            event.topics.remove(row)
        else:
            row.removed, row.updated_by, row.updated_at = True, user.display_name, now
        removed.append(code)
    if not added and not removed:
        raise ServiceError("Темы уже в запрошенном состоянии")
    event.updated_at = now
    _log(db, user, "review.topics", "event", event.id, {"added": added, "removed": removed, "reason": reason})


# ----------------------------------------------------------------------------- дальнейшее рассмотрение


def escalate(db: Session, event: Event, user: User, note: str | None) -> None:
    note = _text(note, MAX_NOTE, "обоснование", required=True)
    now = utcnow()
    event.followup_state = "escalated"
    event.followup_note, event.followup_by, event.followup_at = note, user.display_name, now
    event.updated_at = now
    _log(db, user, "followup.escalate", "event", event.id, {"note": note})


def clear_followup(db: Session, event: Event, user: User) -> None:
    if event.followup_state == "none":
        raise ServiceError("Отметки нет")
    can_decide = "decision:write" in auth.permissions_for(user.role)
    if event.followup_state == "considered" and not can_decide:
        raise ServiceError("Отметку о рассмотрении может снять только руководитель", 403)
    before = event.followup_state
    event.followup_state = "none"
    event.followup_note = event.followup_by = event.followup_at = None
    event.decision_text = event.decision_by = event.decision_at = None
    event.updated_at = utcnow()
    _log(db, user, "followup.clear", "event", event.id, {"from": before})


def record_decision(db: Session, event: Event, user: User, text: str | None) -> None:
    text = _text(text, MAX_COMMENT, "решение", required=True)
    now = utcnow()
    event.followup_state = "considered"
    event.decision_text, event.decision_by, event.decision_at = text, user.display_name, now
    event.updated_at = now
    # Текст решения ограничен правами, а журнал читают шире — в журнал идёт только отпечаток.
    _log(db, user, "followup.decision", "event", event.id,
         {"text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "length": len(text)})


# ----------------------------------------------------------------------------- состав карточки


def split(db: Session, event: Event, item_id: int, user: User, taxonomy: Taxonomy, settings: Settings) -> Event:
    item = db.get(Item, item_id)
    if item is None or item.event_id != event.id:
        raise ServiceError("Материал не относится к этой карточке", 404)
    try:
        new_event = events.split_item(db, item, taxonomy, settings.preferred_languages)
    except events.EventError as exc:
        raise ServiceError(str(exc)) from exc
    _log(db, user, "event.split", "event", event.id,
         {"item_id": item.id, "new_event_id": new_event.id, "title": item.title[:200]})
    return new_event


def merge(db: Session, event: Event, target_id: int, user: User, taxonomy: Taxonomy, settings: Settings) -> Event:
    target = db.get(Event, target_id)
    if target is None:
        raise ServiceError("Карточка для объединения не найдена", 404)
    merged_id, merged_title = event.id, event.title[:200]
    try:
        events.merge_events(db, event, target, taxonomy, settings.preferred_languages)
    except events.EventError as exc:
        raise ServiceError(str(exc)) from exc
    _log(db, user, "event.merge", "event", target.id, {"merged_event_id": merged_id, "merged_title": merged_title})
    return target


# ----------------------------------------------------------------------------- подборки


def create_collection(db: Session, user: User, name: str | None, description: str | None) -> Collection:
    name = _text(name, 200, "название", required=True)
    description = _text(description, MAX_NOTE, "описание")
    collection = Collection(name=name, description=description or None, owner_name=user.display_name)
    db.add(collection)
    db.flush()
    _log(db, user, "collection.create", "collection", collection.id, {"name": name})
    return collection


def get_collection(db: Session, collection_id: int) -> Collection:
    collection = db.get(Collection, collection_id)
    if collection is None:
        raise ServiceError("Подборка не найдена", 404)
    return collection


def add_to_collection(db: Session, collection: Collection, event_ids: Sequence[int], user: User) -> int:
    ids = list(dict.fromkeys(int(i) for i in event_ids))
    if not ids:
        raise ServiceError("Не выбраны карточки")
    if len(ids) > 2000:
        raise ServiceError("За один раз можно добавить не более 2000 карточек")
    known = set(db.scalars(select(Event.id).where(Event.id.in_(ids))))
    present = set(db.scalars(select(CollectionEvent.event_id).where(
        CollectionEvent.collection_id == collection.id, CollectionEvent.event_id.in_(ids))))
    added = [i for i in ids if i in known and i not in present]
    now = utcnow()
    for event_id in added:
        db.add(CollectionEvent(collection_id=collection.id, event_id=event_id, added_by=user.display_name, added_at=now))
    if added:
        db.flush()
        _log(db, user, "collection.add", "collection", collection.id, {"event_ids": added, "name": collection.name})
    return len(added)


def remove_from_collection(db: Session, collection: Collection, event_id: int, user: User) -> None:
    link = db.get(CollectionEvent, (collection.id, event_id))
    if link is None:
        raise ServiceError("Карточки нет в подборке", 404)
    db.delete(link)
    _log(db, user, "collection.remove", "collection", collection.id, {"event_id": event_id, "name": collection.name})


def delete_collection(db: Session, collection: Collection, user: User) -> None:
    count = db.scalar(select(func.count()).select_from(CollectionEvent).where(
        CollectionEvent.collection_id == collection.id)) or 0
    db.execute(delete(CollectionEvent).where(CollectionEvent.collection_id == collection.id))
    _log(db, user, "collection.delete", "collection", collection.id, {"name": collection.name, "events": count})
    db.delete(collection)


# ----------------------------------------------------------------------------- реестр источников

_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{2,90}$")
_SOURCE_FIELDS = ("name", "url", "language", "doc_type", "doc_type_default", "tier", "origin", "poll_minutes",
                  "note", "kind", "parser_config")


def _check_parser(kind: str, config: Any) -> None:
    """У источника вида html должны быть корректные правила разбора страницы."""
    if kind != "html":
        return
    try:
        validate_config(config)
    except ValueError as exc:
        raise ServiceError(f"Правила разбора страницы: {exc}") from exc


def _clean_source_fields(data: dict[str, Any], taxonomy: Taxonomy) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "name" in data:
        out["name"] = _text(data["name"], 200, "название", required=True)
    if "url" in data:
        try:
            out["url"] = validate_source_url(data["url"])
        except RegistryError as exc:
            raise ServiceError(str(exc).capitalize()) from exc
    if "language" in data:
        lang = (data["language"] or "").strip().lower() or None
        if lang and not re.fullmatch(r"[a-z]{2,3}", lang):
            raise ServiceError("Язык — двух- или трёхбуквенный код, например en")
        out["language"] = lang
    for field in ("doc_type", "doc_type_default"):
        if field in data:
            code = (data[field] or "").strip() or None
            if code and code not in taxonomy.doc_types:
                raise ServiceError(f"Неизвестный тип документа: {code}")
            out[field] = code
    if "tier" in data:
        if data["tier"] not in ("A", "B", "C"):
            raise ServiceError("Класс надёжности: A, B или C")
        out["tier"] = data["tier"]
    if "origin" in data:
        if data["origin"] not in ("primary", "aggregator"):
            raise ServiceError("Происхождение: primary или aggregator")
        out["origin"] = data["origin"]
    if "poll_minutes" in data:
        try:
            minutes = int(data["poll_minutes"])
        except (TypeError, ValueError) as exc:
            raise ServiceError("Интервал опроса — целое число минут") from exc
        if not 5 <= minutes <= 1440:
            raise ServiceError("Интервал опроса — от 5 до 1440 минут")
        out["poll_minutes"] = minutes
    if "note" in data:
        out["note"] = _text(data["note"], MAX_NOTE, "примечание") or None
    if "kind" in data:
        if data["kind"] not in ("rss", "html"):
            raise ServiceError("Вид источника: rss (лента) или html (страница со списком)")
        out["kind"] = data["kind"]
    if "parser_config" in data:
        config = data["parser_config"]
        if config in (None, "", {}):
            out["parser_config"] = None
        elif not isinstance(config, dict):
            raise ServiceError("Правила разбора страницы должны быть объектом JSON")
        else:
            out["parser_config"] = config
    return out


def propose_source(db: Session, user: User, data: dict[str, Any], taxonomy: Taxonomy) -> Source:
    """Добавляет источник со статусом «Предложен». Опрос начнётся только после утверждения."""
    institution = db.get(Institution, int(data.get("institution_id") or 0))
    if institution is None:
        raise ServiceError("Выберите институт из реестра")
    key = (data.get("key") or "").strip().lower()
    if not _KEY_RE.fullmatch(key):
        raise ServiceError("Ключ источника: латиница в нижнем регистре, цифры и дефис, от 3 символов")
    if db.scalar(select(Source.id).where(Source.key == key)) is not None:
        raise ServiceError(f"Источник с ключом {key} уже есть")
    fields = _clean_source_fields({"tier": "A", "origin": "primary", "poll_minutes": 30, **data}, taxonomy)
    if "name" not in fields or "url" not in fields:
        raise ServiceError("Укажите название и адрес ленты")
    fields.setdefault("kind", "rss")
    _check_parser(fields["kind"], fields.get("parser_config"))
    if fields["kind"] != "html":
        fields["parser_config"] = None
    if db.scalar(select(Source.id).where(Source.url == fields["url"])) is not None:
        raise ServiceError("Лента с таким адресом уже есть в реестре")
    source = Source(key=key, institution_id=institution.id, status="proposed", created_by=actor_label(user),
                    created_at=utcnow(), topic_hints={}, **fields)
    db.add(source)
    db.flush()
    _log(db, user, "source.propose", "source", source.id, {"key": key, "url": source.url, "institution": institution.key})
    return source


def update_source(db: Session, source: Source, user: User, data: dict[str, Any], taxonomy: Taxonomy) -> None:
    fields = _clean_source_fields({k: v for k, v in data.items() if k in _SOURCE_FIELDS}, taxonomy)
    kind = fields.get("kind", source.kind)
    _check_parser(kind, fields.get("parser_config", source.parser_config))
    if kind != "html" and source.parser_config:
        fields["parser_config"] = None
    changes = {k: {"from": getattr(source, k), "to": v} for k, v in fields.items() if getattr(source, k) != v}
    if not changes:
        raise ServiceError("Нет изменений")
    for key, value in fields.items():
        setattr(source, key, value)
    # смена адреса, класса или происхождения меняет то, что утверждалось, — нужно утвердить заново
    if {"url", "tier", "origin"} & changes.keys():
        if "url" in changes:
            source.etag = source.last_modified = source.last_sha256 = None
        if source.status == "approved":
            source.status = "proposed"
            source.approved_by = source.approved_at = None
            source.status_note = "Изменены параметры источника — требуется повторное утверждение"
            changes["status"] = {"from": "approved", "to": "proposed"}
    _log(db, user, "source.update", "source", source.id, {"key": source.key, "changes": changes})


def approve_source(db: Session, source: Source, user: User, note: str | None) -> None:
    if source.status == "approved":
        raise ServiceError("Источник уже утверждён")
    note = _text(note, MAX_NOTE, "примечание")
    now = utcnow()
    before = source.status
    source.status = "approved"
    source.approved_by, source.approved_at = actor_label(user), now
    source.status_note = note or None
    source.next_due_at = now
    source.consecutive_failures = 0
    _log(db, user, "source.approve", "source", source.id, {"key": source.key, "from": before, "note": note})


def suspend_source(db: Session, source: Source, user: User, note: str | None) -> None:
    if source.status == "suspended":
        raise ServiceError("Источник уже приостановлен")
    note = _text(note, MAX_NOTE, "причина", required=True)
    before = source.status
    source.status = "suspended"
    source.status_note = note
    _log(db, user, "source.suspend", "source", source.id, {"key": source.key, "from": before, "note": note})


def get_source(db: Session, source_id: int) -> Source:
    source = db.get(Source, source_id)
    if source is None:
        raise ServiceError("Источник не найден", 404)
    return source


def parse_iso(value: str | None, what: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ServiceError(f"Некорректная дата в параметре {what}") from exc
    if parsed.tzinfo is None:
        from .timeutil import UTC

        parsed = parsed.replace(tzinfo=UTC)
    return parsed
