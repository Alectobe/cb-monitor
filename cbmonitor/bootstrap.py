"""Подготовка к работе: схема БД, реестр источников, демонстрационные учётные записи."""
from __future__ import annotations

from typing import Any

from . import auth
from . import db as database
from .config import Settings
from .registry import load_registry, sync_registry


def bootstrap(settings: Settings) -> dict[str, Any]:
    database.configure(settings)
    settings.snapshots_dir.mkdir(parents=True, exist_ok=True)
    registry = load_registry(settings.registry_path)
    with database.write_session() as db:
        stats: dict[str, Any] = dict(sync_registry(db, registry))
        stats["registry_version"] = registry.get("version")
        if settings.demo_mode:
            stats["demo_users_created"] = auth.ensure_demo_users(db)
    return stats
