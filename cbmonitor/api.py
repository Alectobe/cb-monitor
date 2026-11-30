"""HTTP API и раздача веб-интерфейса.

Права проверяются на сервере для каждого запроса; поля, на которые у пользователя нет прав
(отметка о рассмотрении, решение), в ответы не попадают вовсе.
"""
from __future__ import annotations

import hashlib
import mimetypes
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from . import __version__, audit, auth, export, service, views
from . import db as database
from .bootstrap import bootstrap
from .classify import Taxonomy, get_taxonomy
from .collector import Collector
from .config import APP_NAME, Settings, get_settings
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
from .evidence import SnapshotStore
from .models import AuditLog, Collection, CollectionEvent, Event, Fetch, Institution, Item, Snapshot, User
from .pagetext import detect_charset
from .service import ServiceError
from .services import LocalCollector, RemoteAnnotator, RemoteCollector, ServiceUnavailable
from .timeutil import iso_utc, utcnow
from .views import EventFilter

WEB_DIR = Path(__file__).parent / "web"
SESSION_COOKIE = "cbm_session"
REQUEST_HEADER = "x-cbm-request"  # защита от CSRF: чужой сайт не может добавить свой заголовок
_UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}
_CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; "
        "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")


# ----------------------------------------------------------------------------- тела запросов


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(max_length=256)


class DemoLoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)


class ReviewIn(BaseModel):
    status: str
    comment: Optional[str] = Field(default=None, max_length=5000)


class CommentIn(BaseModel):
    body: str = Field(max_length=5000)


class PriorityIn(BaseModel):
    level: Optional[str] = None
    reason: Optional[str] = Field(default=None, max_length=2000)


class DocTypeIn(BaseModel):
    code: Optional[str] = None
    reason: Optional[str] = Field(default=None, max_length=2000)


class TopicsIn(BaseModel):
    add: list[str] = Field(default_factory=list, max_length=30)
    remove: list[str] = Field(default_factory=list, max_length=30)
    reason: Optional[str] = Field(default=None, max_length=2000)


class NoteIn(BaseModel):
    note: Optional[str] = Field(default=None, max_length=2000)


class DecisionIn(BaseModel):
    text: str = Field(max_length=5000)


class SplitIn(BaseModel):
    item_id: int


class MergeIn(BaseModel):
    target_id: int


class CollectionIn(BaseModel):
    name: str = Field(max_length=200)
    description: Optional[str] = Field(default=None, max_length=2000)


class CollectionAddIn(BaseModel):
    event_ids: list[int] = Field(max_length=2000)


class SourceIn(BaseModel):
    institution_id: int
    key: str = Field(max_length=96)
    name: str = Field(max_length=200)
    url: str = Field(max_length=1000)
    language: Optional[str] = None
    doc_type: Optional[str] = None
    doc_type_default: Optional[str] = None
    tier: str = "A"
    origin: str = "primary"
    poll_minutes: int = 30
    note: Optional[str] = Field(default=None, max_length=2000)
    kind: str = "rss"
    parser_config: Optional[dict[str, Any]] = None


class SourcePatchIn(BaseModel):
    kind: Optional[str] = None
    parser_config: Optional[dict[str, Any]] = None
    name: Optional[str] = Field(default=None, max_length=200)
    url: Optional[str] = Field(default=None, max_length=1000)
    language: Optional[str] = None
    doc_type: Optional[str] = None
    doc_type_default: Optional[str] = None
    tier: Optional[str] = None
    origin: Optional[str] = None
    poll_minutes: Optional[int] = None
    note: Optional[str] = Field(default=None, max_length=2000)


class CollectIn(BaseModel):
    source_ids: Optional[list[int]] = Field(default=None, max_length=500)


# ----------------------------------------------------------------------------- зависимости


def current_user(request: Request) -> User:
    with database.read_session() as db:
        user = auth.resolve_session(db, request.cookies.get(SESSION_COOKIE))
    if user is None:
        raise HTTPException(status_code=401, detail="Требуется вход в систему")
    return user


def require(permission: str) -> Callable[..., User]:
    def dependency(user: User = Depends(current_user)) -> User:
        if permission not in auth.permissions_for(user.role):
            raise HTTPException(status_code=403, detail="Недостаточно прав для этого действия")
        return user

    return dependency


def require_any(*permissions: str) -> Callable[..., User]:
    def dependency(user: User = Depends(current_user)) -> User:
        if not set(permissions) & auth.permissions_for(user.role):
            raise HTTPException(status_code=403, detail="Недостаточно прав для этого действия")
        return user

    return dependency


def perms_of(user: User) -> frozenset[str]:
    return auth.permissions_for(user.role)


def event_filter(
    q: str = Query(default="", max_length=200),
    time_from: Optional[str] = Query(default=None, alias="from"),
    time_to: Optional[str] = Query(default=None, alias="to"),
    date_field: str = "event",
    priority: list[str] = Query(default=[]),
    status: list[str] = Query(default=[]),
    doc_type: list[str] = Query(default=[]),
    topic: list[str] = Query(default=[]),
    country: list[str] = Query(default=[]),
    region: list[str] = Query(default=[]),
    institution: list[int] = Query(default=[]),
    reliability: list[str] = Query(default=[]),
    language: list[str] = Query(default=[]),
    followup: list[str] = Query(default=[]),
    has_duplicates: bool = False,
    changed: bool = False,
    provenance_issues: bool = False,
    collection: Optional[int] = None,
    ids: Optional[str] = Query(default=None, max_length=20000),
    user: User = Depends(current_user),
) -> EventFilter:
    if followup and "followup:read" not in perms_of(user):
        raise HTTPException(status_code=403, detail="Фильтр по отметке о рассмотрении недоступен")
    id_list: list[int] = []
    if ids:
        try:
            id_list = [int(x) for x in ids.split(",") if x.strip()]
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Некорректный список карточек") from exc
    return EventFilter(
        q=q.strip(), time_from=service.parse_iso(time_from, "from"), time_to=service.parse_iso(time_to, "to"),
        date_field="received" if date_field == "received" else "event",
        priority=priority, status=status, doc_type=doc_type, topic=topic, country=country, region=region,
        institution=institution, reliability=reliability, language=language, followup=followup,
        has_duplicates=has_duplicates, changed=changed, provenance_issues=provenance_issues,
        collection=collection, ids=id_list,
    )


def user_json(user: User) -> dict[str, Any]:
    return {"id": user.id, "username": user.username, "display_name": user.display_name, "role": user.role,
            "role_label": auth.ROLES.get(user.role, user.role), "is_demo": user.is_demo}


_XML_ENCODING = re.compile(rb"""<\?xml[^>]*encoding\s*=\s*["']([A-Za-z0-9._\-]+)["']""")


def _fragment_matches(snapshot: bytes, content_type: str | None, piece: bytes, expected: str) -> bool:
    """Совпадает ли участок снимка с сохранённой записью. Кодировка берётся из XML-объявления
    ленты либо из заголовка и <meta charset> HTML-страницы."""
    candidates = []
    match = _XML_ENCODING.search(snapshot[:300])
    if match:
        candidates.append(match.group(1).decode("ascii", "replace"))
    candidates += [detect_charset(snapshot, content_type), "utf-8"]
    for encoding in candidates:
        try:
            if piece.decode(encoding, errors="replace") == expected:
                return True
        except LookupError:
            continue
    return False


# ----------------------------------------------------------------------------- приложение


def create_app(settings: Settings | None = None, *, scheduler: bool = True,
               transport: httpx.BaseTransport | None = None, mode: str = "all",
               collector_client: httpx.Client | None = None, annotator_client: httpx.Client | None = None) -> FastAPI:
    """Приложение API.

    ``mode="all"`` — один процесс: при старте готовит базу и реестр, сборщик работает внутри.
    ``mode="api"`` — отдельный сервис: база уже подготовлена сервисом migrate, сбор и аннотации
    выполняют сервисы collector и annotator, к ним API обращается по HTTP (см. services.py).
    """
    settings = settings or get_settings()
    if mode not in ("all", "api"):
        raise ValueError(f"Неизвестный режим API: {mode}")
    # в реестре Windows .js бывает сопоставлен с text/plain — модульные скрипты тогда не загрузятся
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("text/css", ".css")
    mimetypes.add_type("image/svg+xml", ".svg")

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # noqa: ANN202
        app.state.store = SnapshotStore(settings.snapshots_dir)
        if mode == "all":
            bootstrap(settings)
            collector = Collector(settings, transport)
            app.state.collector = collector
            app.state.collector_port = LocalCollector(collector, bool(scheduler and settings.scheduler_enabled))
            app.state.annotator_port = None
            if scheduler and settings.scheduler_enabled:
                collector.start()
        else:
            database.configure(settings)
            app.state.collector_port = RemoteCollector(settings.collector_url, settings.service_token, collector_client)
            app.state.annotator_port = (RemoteAnnotator(settings.annotator_url, settings.service_token, annotator_client)
                                        if settings.annotator_url or annotator_client else None)
        try:
            yield
        finally:
            app.state.collector_port.close()
            if app.state.annotator_port is not None:
                app.state.annotator_port.close()
            database.dispose()

    # схема API и её интерактивная документация без входа не публикуются
    app = FastAPI(title=APP_NAME, version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.settings = settings

    def taxonomy() -> Taxonomy:
        return get_taxonomy(settings.taxonomy_path)

    def detail(event_id: int, user: User) -> dict[str, Any]:
        with database.read_session() as db:
            return views.event_detail(db, service.get_event(db, event_id), taxonomy(), perms_of(user))

    @app.middleware("http")
    async def security(request: Request, call_next):  # noqa: ANN001, ANN202
        path = request.url.path
        if request.method in _UNSAFE and path.startswith("/api/") and request.headers.get(REQUEST_HEADER) != "1":
            return JSONResponse({"detail": "Запрос отклонён: нет служебного заголовка"}, status_code=403)
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", _CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        elif path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.exception_handler(ServiceError)
    async def service_error(request: Request, exc: ServiceError):  # noqa: ANN202
        return JSONResponse({"detail": exc.message}, status_code=exc.status)

    @app.exception_handler(ServiceUnavailable)
    async def service_unavailable(request: Request, exc: ServiceUnavailable):  # noqa: ANN202
        return JSONResponse({"detail": exc.message}, status_code=503)

    @app.get("/api/health", include_in_schema=False)
    def health() -> JSONResponse:
        """Проверка готовности для оркестратора: без входа, без данных — только доступность базы."""
        ok = database.ping()
        return JSONResponse({"service": "api", "ok": ok}, status_code=200 if ok else 503)

    # ------------------------------------------------------------------ вход

    def start_session(response: Response, request: Request, token: str) -> None:
        response.set_cookie(SESSION_COOKIE, token, max_age=settings.session_hours * 3600, httponly=True,
                            samesite="strict", secure=request.url.scheme == "https", path="/")

    @app.get("/api/auth/me")
    def me(request: Request) -> dict[str, Any]:
        with database.read_session() as db:
            user = auth.resolve_session(db, request.cookies.get(SESSION_COOKIE))
            demo_users = []
            if user is None and settings.demo_mode:
                demo_users = [user_json(u) for u in db.scalars(
                    select(User).where(User.is_demo.is_(True), User.is_active.is_(True)).order_by(User.id))]
        out: dict[str, Any] = {"app": {"name": APP_NAME, "version": __version__}, "demo_mode": settings.demo_mode,
                               "user": None, "permissions": [], "demo_users": demo_users}
        if user is not None:
            out["user"] = user_json(user)
            out["permissions"] = sorted(perms_of(user))
        return out

    @app.post("/api/auth/login")
    def login(body: LoginIn, request: Request, response: Response) -> dict[str, Any]:
        key = body.username.strip().lower()
        wait = auth.throttle.blocked_for(key)
        if wait:
            raise HTTPException(status_code=429, detail=f"Слишком много попыток. Повторите через {wait} с")
        with database.write_session() as db:
            user = auth.authenticate(db, body.username, body.password)
            if user is None:
                audit.append(db, actor="аноним", action="auth.login_failed", entity_type="user",
                             payload={"username": key})
                token = None
            else:
                token = auth.create_session(db, user, settings.session_hours)
                audit.append(db, actor=service.actor_label(user), role=user.role, action="auth.login",
                             entity_type="user", entity_id=user.id)
        if user is None or token is None:
            auth.throttle.failure(key)
            raise HTTPException(status_code=401, detail="Неверный логин или пароль")
        auth.throttle.success(key)
        start_session(response, request, token)
        return {"user": user_json(user), "permissions": sorted(perms_of(user))}

    @app.post("/api/auth/demo-login")
    def demo_login(body: DemoLoginIn, request: Request, response: Response) -> dict[str, Any]:
        if not settings.demo_mode:
            raise HTTPException(status_code=404, detail="Демо-режим выключен")
        with database.write_session() as db:
            user = db.scalar(select(User).where(User.username == body.username.strip().lower(),
                                                User.is_demo.is_(True), User.is_active.is_(True)))
            if user is None:
                raise HTTPException(status_code=404, detail="Демо-пользователь не найден")
            token = auth.create_session(db, user, settings.session_hours)
            audit.append(db, actor=service.actor_label(user), role=user.role, action="auth.login",
                         entity_type="user", entity_id=user.id, payload={"demo": True})
        start_session(response, request, token)
        return {"user": user_json(user), "permissions": sorted(perms_of(user))}

    @app.post("/api/auth/logout")
    def logout(request: Request, response: Response) -> dict[str, bool]:
        with database.write_session() as db:
            auth.destroy_session(db, request.cookies.get(SESSION_COOKIE))
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"ok": True}

    # ------------------------------------------------------------------ справочники и сводка

    @app.get("/api/meta")
    def meta(user: User = Depends(require("feed:read"))) -> dict[str, Any]:
        tax = taxonomy()
        with database.read_session() as db:
            institutions = [views.institution_brief(i) for i in db.scalars(select(Institution).order_by(Institution.short))]
        countries = sorted({(i["country_code"], i["country"], i["region"]) for i in institutions}, key=lambda c: c[1])
        out: dict[str, Any] = {
            "taxonomy_version": tax.version,
            "topics": [{"code": t.code, "label": t.label, "short": t.short} for t in tax.topics.values()],
            "doc_types": [{"code": d.code, "label": d.label, "short": d.short} for d in tax.doc_types.values()],
            "priorities": [{"code": k, "label": v} for k, v in PRIORITIES.items()],
            "statuses": [{"code": k, "label": v} for k, v in REVIEW_STATUSES.items()],
            "reliability": [{"code": k, "label": v} for k, v in RELIABILITY.items()],
            "languages": LANGUAGES,
            "institutions": institutions,
            "countries": [{"code": c, "name": n, "region": r} for c, n, r in countries],
            "regions": sorted({i["region"] for i in institutions}),
            "institution_kinds": INSTITUTION_KINDS,
            "link_reasons": LINK_REASONS,
            "page_statuses": PAGE_STATUSES,
            "source_statuses": SOURCE_STATUSES,
            "roles": auth.ROLES,
        }
        if "followup:read" in perms_of(user):
            out["followup_states"] = [{"code": k, "label": v} for k, v in FOLLOWUP_STATES.items()]
        return out

    @app.get("/api/stats")
    def stats(user: User = Depends(require("feed:read"))) -> dict[str, Any]:
        with database.read_session() as db:
            out = views.stats(db)
        status = app.state.collector_port.status()
        out["scheduler"] = bool(status.pop("scheduler", False))
        out["collector"] = status
        annotator = app.state.annotator_port
        if annotator is not None:
            out["llm"] = annotator.llm_state()
        elif mode == "all":
            out["llm"] = app.state.collector_port.llm_state()
        else:
            out["llm"] = {"enabled": False, "model": None, "disabled_reason": None}
        return out

    # ------------------------------------------------------------------ лента и карточка

    @app.get("/api/events")
    def events_list(f: EventFilter = Depends(event_filter), sort: str = "time_desc",
                    limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0),
                    user: User = Depends(require("feed:read"))) -> dict[str, Any]:
        with database.read_session() as db:
            return views.list_events(db, f, sort, limit, offset, taxonomy(), perms_of(user))

    @app.get("/api/events/facets")
    def events_facets(f: EventFilter = Depends(event_filter),
                      user: User = Depends(require("feed:read"))) -> dict[str, Any]:
        with database.read_session() as db:
            return views.facets(db, f)

    @app.get("/api/events/{event_id}")
    def event_get(event_id: int, user: User = Depends(require("feed:read"))) -> dict[str, Any]:
        return detail(event_id, user)

    @app.post("/api/events/{event_id}/review")
    def event_review(event_id: int, body: ReviewIn, user: User = Depends(require("review:write"))) -> dict[str, Any]:
        with database.write_session() as db:
            service.set_review_status(db, service.get_event(db, event_id), user, body.status, body.comment)
        return detail(event_id, user)

    @app.post("/api/events/{event_id}/comments")
    def event_comment(event_id: int, body: CommentIn, user: User = Depends(require("review:write"))) -> dict[str, Any]:
        with database.write_session() as db:
            service.add_comment(db, service.get_event(db, event_id), user, body.body)
        return detail(event_id, user)

    @app.post("/api/events/{event_id}/priority")
    def event_priority(event_id: int, body: PriorityIn, user: User = Depends(require("review:write"))) -> dict[str, Any]:
        with database.write_session() as db:
            service.set_priority(db, service.get_event(db, event_id), user, body.level, body.reason)
        return detail(event_id, user)

    @app.post("/api/events/{event_id}/doc-type")
    def event_doc_type(event_id: int, body: DocTypeIn, user: User = Depends(require("review:write"))) -> dict[str, Any]:
        with database.write_session() as db:
            service.set_doc_type(db, service.get_event(db, event_id), user, body.code, body.reason, taxonomy())
        return detail(event_id, user)

    @app.post("/api/events/{event_id}/topics")
    def event_topics(event_id: int, body: TopicsIn, user: User = Depends(require("review:write"))) -> dict[str, Any]:
        with database.write_session() as db:
            service.set_topics(db, service.get_event(db, event_id), user, body.add, body.remove, body.reason, taxonomy())
        return detail(event_id, user)

    @app.post("/api/events/{event_id}/followup/escalate")
    def event_escalate(event_id: int, body: NoteIn, user: User = Depends(require("followup:escalate"))) -> dict[str, Any]:
        with database.write_session() as db:
            service.escalate(db, service.get_event(db, event_id), user, body.note)
        return detail(event_id, user)

    @app.post("/api/events/{event_id}/followup/clear")
    def event_followup_clear(event_id: int, user: User = Depends(require("followup:escalate"))) -> dict[str, Any]:
        with database.write_session() as db:
            service.clear_followup(db, service.get_event(db, event_id), user)
        return detail(event_id, user)

    @app.post("/api/events/{event_id}/followup/decision")
    def event_decision(event_id: int, body: DecisionIn, user: User = Depends(require("decision:write"))) -> dict[str, Any]:
        with database.write_session() as db:
            service.record_decision(db, service.get_event(db, event_id), user, body.text)
        return detail(event_id, user)

    @app.post("/api/events/{event_id}/split")
    def event_split(event_id: int, body: SplitIn, user: User = Depends(require("review:write"))) -> dict[str, Any]:
        with database.write_session() as db:
            new_event = service.split(db, service.get_event(db, event_id), body.item_id, user, taxonomy(), settings)
            new_id = new_event.id
        return {"event": detail(event_id, user), "new_event_id": new_id}

    @app.post("/api/events/{event_id}/merge")
    def event_merge(event_id: int, body: MergeIn, user: User = Depends(require("review:write"))) -> dict[str, Any]:
        with database.write_session() as db:
            target = service.merge(db, service.get_event(db, event_id), body.target_id, user, taxonomy(), settings)
            target_id = target.id
        return detail(target_id, user)

    # ------------------------------------------------------------------ доказательства

    @app.get("/api/items/{item_id}/verify")
    def item_verify(item_id: int, user: User = Depends(require("feed:read"))) -> dict[str, Any]:
        """Пересчитывает sha256 снимков материала и сверяет сохранённый фрагмент со снимком."""
        store: SnapshotStore = app.state.store
        with database.read_session() as db:
            item = db.get(Item, item_id)
            if item is None:
                raise HTTPException(status_code=404, detail="Материал не найден")
            out: dict[str, Any] = {"item_id": item.id, "checked_at": iso_utc(utcnow()), "snapshot": None,
                                   "first_snapshot": None, "fragment": None, "page": None}
            current = item.version_snapshot or item.snapshot
            if current is not None:
                check = store.verify(current.rel_path, current.sha256)
                out["snapshot"] = {**check, "id": current.id}
                if check["ok"] and item.raw_fragment and item.raw_start is not None and item.raw_end is not None:
                    data = store.read(current.rel_path)
                    piece = data[item.raw_start:item.raw_end]
                    out["fragment"] = {
                        "ok": _fragment_matches(data, current.content_type, piece, item.raw_fragment),
                        "bytes": len(piece), "start": item.raw_start, "end": item.raw_end,
                    }
            if item.snapshot is not None and current is not None and item.snapshot.id != current.id:
                out["first_snapshot"] = {**store.verify(item.snapshot.rel_path, item.snapshot.sha256), "id": item.snapshot.id}
            if item.page_snapshot is not None:
                page = item.page_snapshot
                out["page"] = {**store.verify(page.rel_path, page.sha256), "id": page.id}
        checks = [c for c in (out["snapshot"], out["first_snapshot"], out["fragment"], out["page"]) if c]
        out["ok"] = bool(checks) and all(c["ok"] for c in checks)
        return out

    @app.get("/api/snapshots/{snapshot_id}/raw")
    def snapshot_raw(snapshot_id: int, user: User = Depends(require("feed:read"))) -> FileResponse:
        store: SnapshotStore = app.state.store
        with database.read_session() as db:
            snap = db.get(Snapshot, snapshot_id)
            if snap is None:
                raise HTTPException(status_code=404, detail="Снимок не найден")
            rel_path, sha, kind = snap.rel_path, snap.sha256, snap.kind
        try:
            path = store.resolve(rel_path)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Снимок не найден") from exc
        if not path.is_file():
            raise HTTPException(status_code=410, detail="Файл снимка отсутствует в хранилище")
        # всегда как вложение и без определения типа: содержимое внешнее, в браузере оно исполняться не должно
        return FileResponse(path, media_type="application/octet-stream",
                            filename=f"{kind}-{sha[:16]}{path.suffix}")

    # ------------------------------------------------------------------ реестр источников и сбор

    @app.get("/api/sources")
    def sources_list(user: User = Depends(require("sources:read"))) -> dict[str, Any]:
        with database.read_session() as db:
            return {"items": views.list_sources(db)}

    @app.post("/api/sources")
    def source_create(body: SourceIn, user: User = Depends(require("sources:manage"))) -> dict[str, Any]:
        with database.write_session() as db:
            source = service.propose_source(db, user, body.model_dump(), taxonomy())
            return views.source_row(source, source.institution, utcnow())

    @app.patch("/api/sources/{source_id}")
    def source_update(source_id: int, body: SourcePatchIn, user: User = Depends(require("sources:manage"))) -> dict[str, Any]:
        with database.write_session() as db:
            source = service.get_source(db, source_id)
            service.update_source(db, source, user, body.model_dump(exclude_unset=True), taxonomy())
            return views.source_row(source, source.institution, utcnow())

    @app.post("/api/sources/{source_id}/approve")
    def source_approve(source_id: int, body: NoteIn, user: User = Depends(require("sources:approve"))) -> dict[str, Any]:
        with database.write_session() as db:
            source = service.get_source(db, source_id)
            service.approve_source(db, source, user, body.note)
            return views.source_row(source, source.institution, utcnow())

    @app.post("/api/sources/{source_id}/suspend")
    def source_suspend(source_id: int, body: NoteIn,
                       user: User = Depends(require_any("sources:approve", "sources:manage"))) -> dict[str, Any]:
        with database.write_session() as db:
            source = service.get_source(db, source_id)
            service.suspend_source(db, source, user, body.note)
            return views.source_row(source, source.institution, utcnow())

    @app.post("/api/sources/{source_id}/preview")
    def source_preview(source_id: int,
                       user: User = Depends(require_any("sources:manage", "sources:approve"))) -> dict[str, Any]:
        """Пробный разбор источника без записи в базу: проверить адрес и правила до утверждения."""
        with database.read_session() as db:
            service.get_source(db, source_id)  # 404 до обращения к сборщику
        try:
            return app.state.collector_port.preview(source_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Источник не найден") from exc

    @app.get("/api/sources/{source_id}/fetches")
    def source_fetches(source_id: int, limit: int = Query(default=30, ge=1, le=200),
                       user: User = Depends(require("sources:read"))) -> dict[str, Any]:
        with database.read_session() as db:
            service.get_source(db, source_id)
            rows = db.scalars(select(Fetch).where(Fetch.source_id == source_id).order_by(Fetch.id.desc()).limit(limit))
            return {"items": [views.fetch_row(f) for f in rows]}

    @app.post("/api/collect")
    def collect_now(body: CollectIn, user: User = Depends(require("collect:run"))) -> dict[str, Any]:
        if not app.state.collector_port.start_run(body.source_ids or None):
            raise HTTPException(status_code=409, detail="Сбор уже выполняется")
        with database.write_session() as db:
            audit.append(db, actor=service.actor_label(user), role=user.role, action="collect.manual",
                         entity_type="system", payload={"source_ids": body.source_ids or "все утверждённые"})
        return {"started": True}

    @app.get("/api/collect/status")
    def collect_status(user: User = Depends(require("feed:read"))) -> dict[str, Any]:
        status = app.state.collector_port.status()
        status.pop("scheduler", None)
        return status

    # ------------------------------------------------------------------ подборки

    @app.get("/api/collections")
    def collections_list(user: User = Depends(require("collections:write"))) -> dict[str, Any]:
        with database.read_session() as db:
            counts = dict(db.execute(select(CollectionEvent.collection_id, func.count())
                                     .group_by(CollectionEvent.collection_id)).all())
            rows = db.scalars(select(Collection).order_by(Collection.created_at.desc()))
            return {"items": [
                {"id": c.id, "name": c.name, "description": c.description, "owner": c.owner_name,
                 "created_at": iso_utc(c.created_at), "count": counts.get(c.id, 0)} for c in rows]}

    @app.post("/api/collections")
    def collection_create(body: CollectionIn, user: User = Depends(require("collections:write"))) -> dict[str, Any]:
        with database.write_session() as db:
            c = service.create_collection(db, user, body.name, body.description)
            return {"id": c.id, "name": c.name, "description": c.description, "owner": c.owner_name,
                    "created_at": iso_utc(c.created_at), "count": 0}

    @app.post("/api/collections/{collection_id}/events")
    def collection_add(collection_id: int, body: CollectionAddIn,
                       user: User = Depends(require("collections:write"))) -> dict[str, Any]:
        with database.write_session() as db:
            added = service.add_to_collection(db, service.get_collection(db, collection_id), body.event_ids, user)
        return {"added": added}

    @app.delete("/api/collections/{collection_id}/events/{event_id}")
    def collection_remove(collection_id: int, event_id: int,
                          user: User = Depends(require("collections:write"))) -> dict[str, bool]:
        with database.write_session() as db:
            service.remove_from_collection(db, service.get_collection(db, collection_id), event_id, user)
        return {"ok": True}

    @app.delete("/api/collections/{collection_id}")
    def collection_delete(collection_id: int, user: User = Depends(require("collections:write"))) -> dict[str, bool]:
        with database.write_session() as db:
            service.delete_collection(db, service.get_collection(db, collection_id), user)
        return {"ok": True}

    # ------------------------------------------------------------------ журнал аудита

    @app.get("/api/audit")
    def audit_list(limit: int = Query(default=100, ge=1, le=500), offset: int = Query(default=0, ge=0),
                   action: Optional[str] = Query(default=None, max_length=48),
                   actor: Optional[str] = Query(default=None, max_length=128),
                   entity_type: Optional[str] = Query(default=None, max_length=24),
                   entity_id: Optional[int] = None,
                   user: User = Depends(require("audit:read"))) -> dict[str, Any]:
        conds = []
        if action:
            conds.append(AuditLog.action.startswith(action, autoescape=True))
        if actor:
            conds.append(AuditLog.actor.icontains(actor, autoescape=True))
        if entity_type:
            conds.append(AuditLog.entity_type == entity_type)
        if entity_id is not None:
            conds.append(AuditLog.entity_id == entity_id)
        with database.read_session() as db:
            total = db.scalar(select(func.count()).select_from(AuditLog).where(*conds)) or 0
            rows = db.scalars(select(AuditLog).where(*conds).order_by(AuditLog.id.desc()).limit(limit).offset(offset))
            actions = sorted(db.scalars(select(AuditLog.action).distinct()))
            return {"total": total, "items": [views.audit_row(r) for r in rows], "actions": actions}

    @app.get("/api/audit/verify")
    def audit_verify(user: User = Depends(require("audit:read"))) -> dict[str, Any]:
        with database.read_session() as db:
            return audit.verify_chain(db)

    # ------------------------------------------------------------------ экспорт

    @app.get("/api/export")
    def export_cards(fmt: str = Query(default="csv", alias="format"), f: EventFilter = Depends(event_filter),
                     sort: str = "time_desc", user: User = Depends(require("export"))) -> Response:
        formats = {"csv": ("text/csv; charset=utf-8", "csv"), "json": ("application/json", "json"),
                   "html": ("text/html; charset=utf-8", "html"), "zip": ("application/zip", "zip")}
        if fmt not in formats:
            raise HTTPException(status_code=400, detail="Формат экспорта: csv, json, html или zip")
        limit = export.MAX_ZIP_EVENTS if fmt == "zip" else export.MAX_EVENTS
        tax, perms = taxonomy(), perms_of(user)
        now = utcnow()
        with database.read_session() as db:
            conds = views.conditions(f)
            total = db.scalar(select(func.count()).select_from(Event).where(*conds)) or 0
            if total == 0:
                raise HTTPException(status_code=400, detail="Условиям не соответствует ни одна карточка")
            if total > limit:
                raise HTTPException(status_code=400, detail=(
                    f"Выборка слишком велика: {total} карточек при пределе {limit} для этого формата. Сузьте условия."))
            order = views.SORTS.get(sort, views.SORTS["time_desc"])
            rows = list(db.scalars(select(Event).where(*conds).order_by(*order)))
            cards = [views.event_detail(db, e, tax, perms, full=False) for e in rows]
            head = audit.verify_chain(db)
        meta_info = {
            "generated_at": iso_utc(now), "generated_by": service.actor_label(user),
            "app": f"{APP_NAME} {__version__}", "taxonomy_version": tax.version, "count": len(cards),
            "criteria": f.describe(tax), "audit_chain": {"ok": head["ok"], "head": head.get("head"), "entries": head["count"]},
        }
        try:
            if fmt == "csv":
                data = export.to_csv(cards, perms)
            elif fmt == "json":
                data = export.to_json(cards, meta_info)
            elif fmt == "html":
                data = export.to_html(cards, meta_info, perms)
            else:
                data = export.to_zip(cards, meta_info, perms, app.state.store)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        with database.write_session() as db:
            audit.append(db, actor=service.actor_label(user), role=user.role, action="export.create",
                         entity_type="export", payload={
                             "format": fmt, "count": len(cards), "criteria": meta_info["criteria"],
                             "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)})
        media, ext = formats[fmt]
        name = f"cbmonitor-{now:%Y%m%d-%H%M%S}.{ext}"
        return Response(content=data, media_type=media,
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    # ------------------------------------------------------------------ веб-интерфейс

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        icon = WEB_DIR / "favicon.svg"
        if icon.is_file():
            return FileResponse(icon, media_type="image/svg+xml")
        return Response(status_code=204)

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
    return app
