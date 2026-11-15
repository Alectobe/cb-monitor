"""Реестр источников: чтение sources.yaml, проверка и синхронизация с БД."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from .htmllist import validate_config
from .models import Institution, Source
from .timeutil import utcnow

_TIERS = ("A", "B", "C")
_ORIGINS = ("primary", "aggregator")
_SOURCE_KINDS = ("rss", "html")
_KINDS = ("central_bank", "supervisor", "standard_setter", "international")


class RegistryError(ValueError):
    pass


def validate_source_url(url: Any) -> str:
    if not isinstance(url, str) or not url.strip():
        raise RegistryError("не указан адрес ленты")
    url = url.strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise RegistryError(f"адрес ленты должен начинаться с http(s)://: {url!r}")
    if len(url) > 1000:
        raise RegistryError("адрес ленты слишком длинный")
    return url


def load_registry(path: Path) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except (OSError, yaml.YAMLError) as exc:
        raise RegistryError(f"Не удалось прочитать реестр {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("institutions"), list):
        raise RegistryError("В реестре должен быть список institutions")
    countries = data.get("countries") or {}
    seen_inst: set[str] = set()
    seen_src: set[str] = set()
    for inst in data["institutions"]:
        where = f"институт {inst.get('key')!r}"
        for req in ("key", "name", "name_ru", "short", "country", "domains"):
            if not inst.get(req):
                raise RegistryError(f"{where}: не заполнено поле {req}")
        if inst["key"] in seen_inst:
            raise RegistryError(f"{where}: ключ повторяется")
        seen_inst.add(inst["key"])
        if str(inst["country"]) not in countries:
            raise RegistryError(f"{where}: страна {inst['country']!r} не описана в разделе countries")
        if inst.get("kind", "central_bank") not in _KINDS:
            raise RegistryError(f"{where}: неизвестный вид {inst.get('kind')!r}")
        if int(inst.get("weight", 1)) not in (1, 2, 3):
            raise RegistryError(f"{where}: weight должен быть 1, 2 или 3")
        for src in inst.get("sources") or []:
            swhere = f"источник {src.get('key')!r}"
            if not src.get("key") or not src.get("name"):
                raise RegistryError(f"{swhere} ({where}): не заполнены key/name")
            if src["key"] in seen_src:
                raise RegistryError(f"{swhere}: ключ повторяется")
            seen_src.add(src["key"])
            try:
                validate_source_url(src.get("url"))
            except RegistryError as exc:
                raise RegistryError(f"{swhere}: {exc}") from exc
            if src.get("tier", "A") not in _TIERS:
                raise RegistryError(f"{swhere}: tier должен быть A, B или C")
            if src.get("origin", "primary") not in _ORIGINS:
                raise RegistryError(f"{swhere}: origin должен быть primary или aggregator")
            if int(src.get("poll_minutes", 30)) < 5:
                raise RegistryError(f"{swhere}: poll_minutes не меньше 5")
            if not isinstance(src.get("topic_hints", {}), dict):
                raise RegistryError(f"{swhere}: topic_hints должен быть словарём")
            kind = src.get("kind", "rss")
            if kind not in _SOURCE_KINDS:
                raise RegistryError(f"{swhere}: kind должен быть rss или html")
            if kind == "html":
                try:
                    validate_config(src.get("html"))
                except ValueError as exc:
                    raise RegistryError(f"{swhere}: {exc}") from exc
            elif src.get("html"):
                raise RegistryError(f"{swhere}: поле html допустимо только при kind: html")
            if src.get("status", "approved") not in ("approved", "proposed", "suspended"):
                raise RegistryError(f"{swhere}: status должен быть approved, proposed или suspended")
    return data


def sync_registry(db: Session, data: dict[str, Any], now: datetime | None = None) -> dict[str, int]:
    """Приводит БД в соответствие с реестром. Статусы уже существующих источников не меняются."""
    now = now or utcnow()
    countries = data.get("countries") or {}
    approver = (data.get("approval") or {}).get("approved_by") or f"Реестр sources.yaml {data.get('version', '')}"
    stats = {"institutions_new": 0, "institutions_updated": 0, "sources_new": 0, "sources_updated": 0}

    for inst_def in data["institutions"]:
        country = countries[str(inst_def["country"])]
        inst = db.scalar(select(Institution).where(Institution.key == inst_def["key"]))
        if inst is None:
            inst = Institution(key=inst_def["key"])
            db.add(inst)
            stats["institutions_new"] += 1
        else:
            stats["institutions_updated"] += 1
        inst.name = inst_def["name"]
        inst.name_ru = inst_def["name_ru"]
        inst.short = inst_def["short"]
        inst.country_code = str(inst_def["country"])
        inst.country_ru = country["name"]
        inst.region = country["region"]
        inst.kind = inst_def.get("kind", "central_bank")
        inst.weight = int(inst_def.get("weight", 1))
        inst.timezone = inst_def.get("timezone", "UTC")
        inst.domains = [str(d).lower() for d in inst_def["domains"]]
        inst.aliases = list(inst_def.get("aliases") or [])
        db.flush()

        for src_def in inst_def.get("sources") or []:
            src = db.scalar(select(Source).where(Source.key == src_def["key"]))
            url = validate_source_url(src_def["url"])
            if src is None:
                src = Source(
                    key=src_def["key"], institution_id=inst.id, url=url,
                    status=src_def.get("status", "approved"), status_note=src_def.get("status_note"),
                    created_by="реестр", created_at=now,
                )
                if src.status == "approved":
                    src.approved_by = approver
                    src.approved_at = now
                db.add(src)
                stats["sources_new"] += 1
            else:
                stats["sources_updated"] += 1
                if src.url != url:
                    src.url = url
                    src.etag = src.last_modified = src.last_sha256 = None
            src.institution_id = inst.id
            src.name = src_def["name"]
            src.kind = src_def.get("kind", "rss")
            src.parser_config = dict(src_def["html"]) if src.kind == "html" else None
            src.language = src_def.get("language")
            src.doc_type = src_def.get("doc_type")
            src.doc_type_default = src_def.get("doc_type_default")
            src.topic_hints = dict(src_def.get("topic_hints") or {})
            src.tier = src_def.get("tier", "A")
            src.origin = src_def.get("origin", "primary")
            src.poll_minutes = int(src_def.get("poll_minutes", 30))
            src.note = src_def.get("note")
    db.flush()
    return stats
