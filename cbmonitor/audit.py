"""Журнал аудита с хеш-цепочкой.

Каждая запись включает хеш предыдущей: hash = sha256(prev_hash, ts, actor, role, action,
entity, payload). Изменение или удаление записи в середине журнала разрывает цепочку, и
проверка указывает первую повреждённую запись.

Запись добавляется в той же транзакции, что и действие: действие без записи в журнале
(и наоборот) невозможно. Целостность цепочки обеспечивает сериализация записи в db.write_session().
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import AuditLog

GENESIS = "0" * 64


def canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _digest(prev_hash: str, ts: str, actor: str, role: str, action: str, entity_type: str,
            entity_id: int | None, payload_json: str) -> str:
    material = canonical([prev_hash, ts, actor, role, action, entity_type, entity_id, payload_json])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def append(db: Session, *, actor: str, role: str = "", action: str, entity_type: str,
           entity_id: int | None = None, payload: dict[str, Any] | None = None) -> AuditLog:
    """Добавляет запись в журнал. Вызывать только внутри db.write_session()."""
    prev = db.scalar(select(AuditLog.hash).order_by(AuditLog.id.desc()).limit(1)) or GENESIS
    ts = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    payload_json = canonical(payload or {})
    row = AuditLog(
        ts=ts, actor=actor, actor_role=role, action=action, entity_type=entity_type, entity_id=entity_id,
        payload=payload_json, prev_hash=prev,
        hash=_digest(prev, ts, actor, role, action, entity_type, entity_id, payload_json),
    )
    db.add(row)
    db.flush()
    return row


def verify_chain(db: Session) -> dict[str, Any]:
    """Проверяет всю цепочку. Возвращает число записей и первую повреждённую, если есть."""
    prev = GENESIS
    count = 0
    for row in db.scalars(select(AuditLog).order_by(AuditLog.id).execution_options(yield_per=500)):
        count += 1
        if row.prev_hash != prev:
            return {"ok": False, "count": count, "broken_at": row.id,
                    "reason": "Нарушена связь с предыдущей записью (запись удалена или вставлена)"}
        expected = _digest(row.prev_hash, row.ts, row.actor, row.actor_role, row.action,
                           row.entity_type, row.entity_id, row.payload)
        if expected != row.hash:
            return {"ok": False, "count": count, "broken_at": row.id,
                    "reason": "Содержимое записи не соответствует её хешу (запись изменена)"}
        prev = row.hash
    return {"ok": True, "count": count, "head": prev if count else None, "broken_at": None, "reason": None}


def count(db: Session) -> int:
    return db.scalar(select(func.count(AuditLog.id))) or 0
