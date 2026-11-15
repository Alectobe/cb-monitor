"""Хранилище доказательств происхождения.

Сырой ответ источника сохраняется в файл, имя которого — sha256 содержимого. Файл хранится
без сжатия и перекодирования, поэтому целостность можно проверить штатными средствами ОС:

    certutil -hashfile <файл> SHA256        (Windows)
    sha256sum <файл>                         (Linux/macOS)
"""
from __future__ import annotations

import hashlib
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Snapshot

_EXT_BY_TYPE = {
    "text/html": ".html", "application/xhtml+xml": ".html", "application/pdf": ".pdf",
    "application/rss+xml": ".xml", "application/atom+xml": ".xml", "application/xml": ".xml",
    "text/xml": ".xml", "application/json": ".json", "text/plain": ".txt",
}


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def extension_for(content_type: str | None, default: str = ".bin") -> str:
    ctype = (content_type or "").split(";")[0].strip().lower()
    return _EXT_BY_TYPE.get(ctype, default)


class SnapshotStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def put(self, kind: str, data: bytes, ext: str) -> tuple[str, str]:
        """Сохраняет содержимое, возвращает (sha256, относительный путь). Идемпотентно."""
        if kind not in ("feed", "page"):
            raise ValueError(f"неизвестный вид снимка: {kind}")
        sha = sha256_hex(data)
        rel = f"{kind}/{sha[:2]}/{sha}{ext}"
        path = self.root / rel
        if path.exists() and path.stat().st_size == len(data):
            return sha, rel
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_bytes(data)
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                # файл на мгновение занят синхронизацией/антивирусом — повторяем
                if attempt == 4:
                    raise
                time.sleep(0.2 * (attempt + 1))
        return sha, rel

    def resolve(self, rel_path: str) -> Path:
        """Абсолютный путь снимка; выход за пределы хранилища запрещён."""
        root = self.root.resolve()
        path = (root / rel_path).resolve()
        if root != path and root not in path.parents:
            raise ValueError("путь вне хранилища снимков")
        return path

    def read(self, rel_path: str) -> bytes:
        return self.resolve(rel_path).read_bytes()

    def verify(self, rel_path: str, expected_sha256: str) -> dict[str, Any]:
        """Пересчитывает sha256 файла и сравнивает с зафиксированным при получении."""
        try:
            path = self.resolve(rel_path)
        except ValueError:
            return {"ok": False, "exists": False, "expected": expected_sha256, "actual": None}
        if not path.is_file():
            return {"ok": False, "exists": False, "expected": expected_sha256, "actual": None}
        actual = sha256_hex(path.read_bytes())
        return {"ok": actual == expected_sha256, "exists": True, "expected": expected_sha256, "actual": actual}


def save_snapshot(
    db: Session,
    store: SnapshotStore,
    *,
    kind: str,
    body: bytes,
    url: str,
    final_url: str | None,
    fetched_at: datetime,
    http_status: int | None,
    content_type: str | None,
    headers: dict[str, Any],
    ext: str | None = None,
) -> Snapshot:
    """Кладёт содержимое в хранилище и регистрирует снимок в БД (один снимок на один sha256).

    kind="feed" — ответ источника (лента RSS либо страница со списком), kind="page" — копия публикации.
    """
    if ext is None:
        ext = ".xml" if kind == "feed" else extension_for(content_type, ".bin")
    sha, rel = store.put(kind, body, ext)
    existing = db.scalar(select(Snapshot).where(Snapshot.sha256 == sha))
    if existing is not None:
        return existing
    snapshot = Snapshot(
        sha256=sha, kind=kind, url=url, final_url=final_url, fetched_at=fetched_at,
        http_status=http_status, content_type=content_type, bytes=len(body), rel_path=rel,
        headers=headers or {},
    )
    db.add(snapshot)
    db.flush()
    return snapshot
