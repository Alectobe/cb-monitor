"""Модель данных.

Иерархия: Институт → Источник (лента) → Загрузка (Fetch) → Снимок (Snapshot) → Материал (Item)
→ Инфоповод (Event). Карточка в ленте аналитика — это Event: один или несколько Item,
описывающих одну публикацию (та же ссылка в разных лентах, языковые версии, перепубликация).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """Хранит момент времени в UTC и всегда возвращает aware-datetime."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: Optional[datetime], dialect: Any) -> Optional[datetime]:
        if value is None:
            return None
        if value.tzinfo is None:
            return value
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value: Optional[datetime], dialect: Any) -> Optional[datetime]:
        if value is None:
            return None
        return value.replace(tzinfo=timezone.utc)


class Base(DeclarativeBase):
    pass


# --------------------------------------------------------------------------- реестр


class Institution(Base):
    __tablename__ = "institutions"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255))
    name_ru: Mapped[str] = mapped_column(String(255))
    short: Mapped[str] = mapped_column(String(64))
    country_code: Mapped[str] = mapped_column(String(8), index=True)
    country_ru: Mapped[str] = mapped_column(String(128))
    region: Mapped[str] = mapped_column(String(128), index=True)
    kind: Mapped[str] = mapped_column(String(32), default="central_bank")
    weight: Mapped[int] = mapped_column(Integer, default=1)  # системная значимость, 1..3
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    domains: Mapped[list] = mapped_column(JSON, default=list)  # официальные домены
    aliases: Mapped[list] = mapped_column(JSON, default=list)  # названия для сопоставления перепубликаций

    sources: Mapped[list["Source"]] = relationship(back_populates="institution")


class Source(Base):
    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(96), unique=True, index=True)
    institution_id: Mapped[int] = mapped_column(ForeignKey("institutions.id"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    url: Mapped[str] = mapped_column(String(1024))
    kind: Mapped[str] = mapped_column(String(16), default="rss")
    language: Mapped[Optional[str]] = mapped_column(String(8), default=None)
    doc_type: Mapped[Optional[str]] = mapped_column(String(32), default=None)  # все материалы ленты — этого типа
    doc_type_default: Mapped[Optional[str]] = mapped_column(String(32), default=None)  # если правила не сработали
    topic_hints: Mapped[dict] = mapped_column(JSON, default=dict)  # {код темы: вес}
    tier: Mapped[str] = mapped_column(String(1), default="A")  # A | B | C
    origin: Mapped[str] = mapped_column(String(16), default="primary")  # primary | aggregator
    poll_minutes: Mapped[int] = mapped_column(Integer, default=30)
    note: Mapped[Optional[str]] = mapped_column(Text, default=None)
    # правила разбора страницы для источников вида html (см. htmllist.py); у лент RSS — пусто
    parser_config: Mapped[Optional[dict]] = mapped_column(JSON, default=None)

    # утверждение реестра
    status: Mapped[str] = mapped_column(String(16), default="proposed", index=True)
    status_note: Mapped[Optional[str]] = mapped_column(Text, default=None)
    created_by: Mapped[Optional[str]] = mapped_column(String(128), default=None)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    approved_by: Mapped[Optional[str]] = mapped_column(String(128), default=None)
    approved_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, default=None)

    # состояние сбора
    etag: Mapped[Optional[str]] = mapped_column(String(512), default=None)
    last_modified: Mapped[Optional[str]] = mapped_column(String(128), default=None)
    last_sha256: Mapped[Optional[str]] = mapped_column(String(64), default=None)
    last_fetch_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, default=None)
    last_success_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, default=None)
    last_new_item_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, default=None)
    last_http_status: Mapped[Optional[int]] = mapped_column(Integer, default=None)
    last_outcome: Mapped[Optional[str]] = mapped_column(String(24), default=None)
    last_error: Mapped[Optional[str]] = mapped_column(Text, default=None)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    next_due_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, default=None, index=True)
    items_total: Mapped[int] = mapped_column(Integer, default=0)

    institution: Mapped[Institution] = relationship(back_populates="sources")


# --------------------------------------------------------------------------- доказательства


class Snapshot(Base):
    """Сырой ответ источника, сохранённый как файл с именем по sha256 содержимого."""

    __tablename__ = "snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(8))  # feed | page
    url: Mapped[str] = mapped_column(String(2048))
    final_url: Mapped[Optional[str]] = mapped_column(String(2048), default=None)
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime)
    http_status: Mapped[Optional[int]] = mapped_column(Integer, default=None)
    content_type: Mapped[Optional[str]] = mapped_column(String(255), default=None)
    bytes: Mapped[int] = mapped_column(Integer, default=0)
    rel_path: Mapped[str] = mapped_column(String(255))
    headers: Mapped[dict] = mapped_column(JSON, default=dict)


class Fetch(Base):
    """Журнал обращений к источнику: одна строка на каждую попытку загрузки ленты."""

    __tablename__ = "fetches"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"), index=True)
    url: Mapped[str] = mapped_column(String(2048))
    final_url: Mapped[Optional[str]] = mapped_column(String(2048), default=None)
    trigger: Mapped[str] = mapped_column(String(16), default="schedule")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    http_status: Mapped[Optional[int]] = mapped_column(Integer, default=None)
    outcome: Mapped[str] = mapped_column(String(24))  # ok | not_modified | unchanged | blocked | error
    error: Mapped[Optional[str]] = mapped_column(Text, default=None)
    etag: Mapped[Optional[str]] = mapped_column(String(512), default=None)
    last_modified: Mapped[Optional[str]] = mapped_column(String(128), default=None)
    content_type: Mapped[Optional[str]] = mapped_column(String(255), default=None)
    bytes: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[Optional[str]] = mapped_column(String(64), default=None)
    snapshot_id: Mapped[Optional[int]] = mapped_column(ForeignKey("snapshots.id"), default=None)
    headers: Mapped[dict] = mapped_column(JSON, default=dict)
    items_seen: Mapped[int] = mapped_column(Integer, default=0)
    items_new: Mapped[int] = mapped_column(Integer, default=0)
    items_updated: Mapped[int] = mapped_column(Integer, default=0)
    items_skipped_old: Mapped[int] = mapped_column(Integer, default=0)
    parse_warning: Mapped[Optional[str]] = mapped_column(Text, default=None)


# --------------------------------------------------------------------------- материалы и инфоповоды


class Event(Base):
    """Инфоповод — карточка ленты. Поля классификации денормализованы с основного материала."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    primary_item_id: Mapped[Optional[int]] = mapped_column(Integer, default=None)
    institution_id: Mapped[int] = mapped_column(ForeignKey("institutions.id"), index=True)
    country_code: Mapped[str] = mapped_column(String(8), index=True)
    region: Mapped[str] = mapped_column(String(128), index=True)

    title: Mapped[str] = mapped_column(Text, default="")
    excerpt: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(String(2048), default="")
    language: Mapped[str] = mapped_column(String(8), default="und", index=True)
    languages: Mapped[list] = mapped_column(JSON, default=list)
    search_text: Mapped[str] = mapped_column(Text, default="")

    published_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, default=None)
    published_precision: Mapped[str] = mapped_column(String(8), default="none")  # datetime | date | none
    published_local: Mapped[Optional[str]] = mapped_column(String(40), default=None)
    # основание даты у материала, от которого она взята (например, inferred_year — год не указан источником)
    published_basis: Mapped[Optional[str]] = mapped_column(String(64), default=None)
    event_time: Mapped[datetime] = mapped_column(UTCDateTime, index=True)  # ключ хронологии
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    last_item_at: Mapped[datetime] = mapped_column(UTCDateTime)
    item_count: Mapped[int] = mapped_column(Integer, default=1)
    source_count: Mapped[int] = mapped_column(Integer, default=1)

    doc_type: Mapped[str] = mapped_column(String(32), default="other", index=True)
    doc_type_origin: Mapped[str] = mapped_column(String(8), default="auto")
    auto_priority: Mapped[str] = mapped_column(String(8), default="low")
    priority: Mapped[str] = mapped_column(String(8), default="low", index=True)
    priority_origin: Mapped[str] = mapped_column(String(8), default="auto")
    priority_score: Mapped[int] = mapped_column(Integer, default=0)
    reliability: Mapped[str] = mapped_column(String(1), default="A", index=True)
    reliability_flags: Mapped[int] = mapped_column(Integer, default=0)

    # проверка аналитиком
    review_status: Mapped[str] = mapped_column(String(16), default="new", index=True)
    reviewed_by: Mapped[Optional[str]] = mapped_column(String(128), default=None)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, default=None)
    changed_after_review: Mapped[bool] = mapped_column(Boolean, default=False)
    comment_count: Mapped[int] = mapped_column(Integer, default=0)
    last_comment: Mapped[Optional[str]] = mapped_column(Text, default=None)
    last_comment_by: Mapped[Optional[str]] = mapped_column(String(128), default=None)
    last_comment_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, default=None)

    # отметка о дальнейшем рассмотрении / решении (видимость ограничена правами)
    followup_state: Mapped[str] = mapped_column(String(16), default="none", index=True)
    followup_note: Mapped[Optional[str]] = mapped_column(Text, default=None)
    followup_by: Mapped[Optional[str]] = mapped_column(String(128), default=None)
    followup_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, default=None)
    decision_text: Mapped[Optional[str]] = mapped_column(Text, default=None)
    decision_by: Mapped[Optional[str]] = mapped_column(String(128), default=None)
    decision_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, default=None)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    institution: Mapped[Institution] = relationship()
    items: Mapped[list["Item"]] = relationship(back_populates="event", order_by="Item.id")
    topics: Mapped[list["EventTopic"]] = relationship(back_populates="event", cascade="all, delete-orphan")


class Item(Base):
    """Материал — одна запись одной ленты. Неизменяемая часть — доказательство происхождения."""

    __tablename__ = "items"
    __table_args__ = (
        UniqueConstraint("source_id", "guid", name="uq_item_source_guid"),
        Index("ix_items_inst_published", "institution_id", "published_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"), index=True)
    institution_id: Mapped[int] = mapped_column(ForeignKey("institutions.id"), index=True)
    event_id: Mapped[Optional[int]] = mapped_column(ForeignKey("events.id"), index=True, default=None)

    guid: Mapped[str] = mapped_column(String(1024))
    url: Mapped[str] = mapped_column(String(2048), default="")
    url_key: Mapped[str] = mapped_column(String(2048), default="", index=True)
    url_lang_key: Mapped[str] = mapped_column(String(2048), default="", index=True)
    link_host_ok: Mapped[bool] = mapped_column(Boolean, default=False)

    title: Mapped[str] = mapped_column(Text, default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    excerpt: Mapped[str] = mapped_column(Text, default="")
    excerpt_origin: Mapped[str] = mapped_column(String(8), default="none")  # feed | page | none
    categories: Mapped[list] = mapped_column(JSON, default=list)
    language: Mapped[str] = mapped_column(String(8), default="und")
    language_basis: Mapped[str] = mapped_column(String(24), default="")

    published_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, default=None, index=True)
    published_raw: Mapped[Optional[str]] = mapped_column(String(255), default=None)
    published_basis: Mapped[str] = mapped_column(String(64), default="missing")
    published_precision: Mapped[str] = mapped_column(String(8), default="none")
    published_local: Mapped[Optional[str]] = mapped_column(String(40), default=None)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime)
    is_backfill: Mapped[bool] = mapped_column(Boolean, default=False)

    # происхождение
    first_fetch_id: Mapped[Optional[int]] = mapped_column(ForeignKey("fetches.id"), default=None)
    snapshot_id: Mapped[Optional[int]] = mapped_column(ForeignKey("snapshots.id"), default=None)  # первое появление
    # снимок, в котором зафиксирована текущая версия записи (после правки источником — более поздний)
    version_snapshot_id: Mapped[Optional[int]] = mapped_column(ForeignKey("snapshots.id"), default=None)
    raw_fragment: Mapped[Optional[str]] = mapped_column(Text, default=None)
    raw_fragment_sha256: Mapped[Optional[str]] = mapped_column(String(64), default=None)
    raw_start: Mapped[Optional[int]] = mapped_column(Integer, default=None)  # смещения в version_snapshot
    raw_end: Mapped[Optional[int]] = mapped_column(Integer, default=None)
    revision_count: Mapped[int] = mapped_column(Integer, default=0)

    # отпечатки для дедупликации
    content_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    title_key: Mapped[str] = mapped_column(Text, default="")
    link_reason: Mapped[str] = mapped_column(String(16), default="first")
    link_score: Mapped[float] = mapped_column(Float, default=1.0)
    link_detail: Mapped[Optional[str]] = mapped_column(Text, default=None)
    linked_item_id: Mapped[Optional[int]] = mapped_column(Integer, default=None)
    no_auto_merge: Mapped[bool] = mapped_column(Boolean, default=False)

    # автоматическая классификация (с основаниями)
    doc_type: Mapped[str] = mapped_column(String(32), default="other")
    classification: Mapped[dict] = mapped_column(JSON, default=dict)
    priority: Mapped[str] = mapped_column(String(8), default="low")
    priority_score: Mapped[int] = mapped_column(Integer, default=0)
    reliability: Mapped[str] = mapped_column(String(1), default="A")
    reliability_checks: Mapped[list] = mapped_column(JSON, default=list)

    # копия первоисточника
    page_status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    page_snapshot_id: Mapped[Optional[int]] = mapped_column(ForeignKey("snapshots.id"), default=None)
    page_checked_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, default=None)
    page_error: Mapped[Optional[str]] = mapped_column(Text, default=None)

    # ИИ-аннотация (необязательно; всегда помечается как сгенерированная)
    annotation: Mapped[Optional[dict]] = mapped_column(JSON, default=None)

    event: Mapped[Optional[Event]] = relationship(back_populates="items", foreign_keys=[event_id])
    source: Mapped[Source] = relationship()
    institution: Mapped[Institution] = relationship()
    snapshot: Mapped[Optional[Snapshot]] = relationship(foreign_keys=[snapshot_id])
    version_snapshot: Mapped[Optional[Snapshot]] = relationship(foreign_keys=[version_snapshot_id])
    page_snapshot: Mapped[Optional[Snapshot]] = relationship(foreign_keys=[page_snapshot_id])
    first_fetch: Mapped[Optional[Fetch]] = relationship(foreign_keys=[first_fetch_id])
    revisions: Mapped[list["ItemRevision"]] = relationship(back_populates="item", order_by="ItemRevision.id")


class ItemRevision(Base):
    """Прежняя версия материала: источник изменил заголовок или текст после первой фиксации."""

    __tablename__ = "item_revisions"

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("items.id"), index=True)
    replaced_at: Mapped[datetime] = mapped_column(UTCDateTime)
    snapshot_id: Mapped[Optional[int]] = mapped_column(ForeignKey("snapshots.id"), default=None)
    title: Mapped[str] = mapped_column(Text, default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    published_raw: Mapped[Optional[str]] = mapped_column(String(255), default=None)
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    raw_fragment: Mapped[Optional[str]] = mapped_column(Text, default=None)

    item: Mapped[Item] = relationship(back_populates="revisions")


class EventTopic(Base):
    __tablename__ = "event_topics"
    __table_args__ = (UniqueConstraint("event_id", "code", name="uq_event_topic"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"), index=True)
    code: Mapped[str] = mapped_column(String(48), index=True)
    origin: Mapped[str] = mapped_column(String(8), default="auto")  # auto | analyst
    score: Mapped[float] = mapped_column(Float, default=0.0)
    basis: Mapped[dict] = mapped_column(JSON, default=dict)
    removed: Mapped[bool] = mapped_column(Boolean, default=False)  # снята аналитиком
    updated_by: Mapped[Optional[str]] = mapped_column(String(128), default=None)
    updated_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, default=None)

    event: Mapped[Event] = relationship(back_populates="topics")


# --------------------------------------------------------------------------- работа аналитика


class Comment(Base):
    __tablename__ = "comments"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"), index=True)
    author_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), default=None)
    author_name: Mapped[str] = mapped_column(String(128))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Collection(Base):
    """Подборка — именованная доказательная выборка карточек для доклада."""

    __tablename__ = "collections"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[Optional[str]] = mapped_column(Text, default=None)
    owner_name: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class CollectionEvent(Base):
    __tablename__ = "collection_events"

    collection_id: Mapped[int] = mapped_column(ForeignKey("collections.id"), primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"), primary_key=True, index=True)
    added_by: Mapped[str] = mapped_column(String(128))
    added_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


# --------------------------------------------------------------------------- доступ и аудит


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(16))
    password_hash: Mapped[Optional[str]] = mapped_column(String(255), default=None)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, default=None)


class SessionToken(Base):
    __tablename__ = "sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)

    user: Mapped[User] = relationship()


class AuditLog(Base):
    """Журнал действий. Каждая запись содержит хеш предыдущей — правку задним числом видно."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[str] = mapped_column(String(40), index=True)  # ISO 8601, UTC
    actor: Mapped[str] = mapped_column(String(128), index=True)
    actor_role: Mapped[str] = mapped_column(String(16), default="")
    action: Mapped[str] = mapped_column(String(48), index=True)
    entity_type: Mapped[str] = mapped_column(String(24), index=True)
    entity_id: Mapped[Optional[int]] = mapped_column(Integer, index=True, default=None)
    payload: Mapped[str] = mapped_column(Text, default="{}")  # канонический JSON
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64))
