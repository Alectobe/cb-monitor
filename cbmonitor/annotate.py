"""Подготовка ИИ-аннотаций для карточек (необязательно).

Работает либо внутри сборщика (запуск одним процессом), либо отдельным сервисом ``annotator``:
тогда ключ Claude API есть только у него, а сборщик и API о нём не знают.
"""
from __future__ import annotations

import logging
import threading
from typing import Any

from sqlalchemy import case, select

from . import db as database
from .classify import get_taxonomy
from .config import Settings
from .events import recompute_event
from .llm import Annotator, AnnotatorBusy, AnnotatorUnavailable
from .models import Event, Institution, Item
from .timeutil import iso_utc, utcnow

log = logging.getLogger("cbmonitor.annotate")


class AnnotationWorker:
    def __init__(self, settings: Settings, annotator: Annotator | None = None,
                 status: dict[str, Any] | None = None) -> None:
        self.settings = settings
        self._annotator = annotator
        self.disabled: str | None = None  # причина, по которой аннотации отключены до перезапуска
        # общий словарь состояния: внутри сборщика фаза «аннотации» видна в его статусе
        self.status = status if status is not None else {
            "running": False, "phase": None, "done": 0, "total": 0, "started_at": None, "finished_at": None, "last": None,
        }
        self._run_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return self.settings.llm_provider == "anthropic"

    def state(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "model": self.settings.llm_model, "disabled_reason": self.disabled,
                "status": dict(self.status)}

    def run_once(self, limit: int | None = None) -> int:
        """Аннотирует карточки без аннотаций: сначала высокий приоритет, затем свежие."""
        settings = self.settings
        if not self.enabled or self.disabled:
            return 0
        limit = limit or settings.llm_per_run
        if limit <= 0:
            return 0
        if not self._run_lock.acquire(blocking=False):
            return 0
        try:
            return self._run(limit)
        finally:
            self._run_lock.release()

    def _run(self, limit: int) -> int:
        settings = self.settings
        if self._annotator is None:
            try:
                self._annotator = Annotator(settings.llm_model, use_fallbacks=settings.llm_fallbacks)
            except Exception as exc:  # noqa: BLE001 — нет SDK или учётных данных: работаем без аннотаций
                self.disabled = str(exc) or type(exc).__name__
                log.warning("ИИ-аннотации отключены: %s", self.disabled)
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
                self.disabled = str(exc)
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

    # ------------------------------------------------------------------ отдельный сервис

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="cbmonitor-annotator", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        delay = 5.0
        while not self._stop.wait(delay):
            delay = float(self.settings.scheduler_tick_seconds)
            started = utcnow()
            try:
                annotated = self.run_once()
            except Exception:  # noqa: BLE001
                log.exception("Сбой прохода аннотаций")
                annotated = 0
            finally:
                self.status.update(running=False, phase=None)
            if annotated or self.status.get("total"):
                self.status.update(started_at=iso_utc(started), finished_at=iso_utc(utcnow()),
                                   last={"annotated": annotated})
