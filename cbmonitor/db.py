"""Подключение к БД и транзакции.

Запись сериализована одной блокировкой на процесс. Это снимает гонки SQLite (один писатель)
и гарантирует, что хеш-цепочка журнала аудита не разветвится: каждая пишущая транзакция
видит последнюю зафиксированную запись журнала.
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import URL, Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import Settings

_engine: Engine | None = None
_factory: sessionmaker[Session] | None = None
_write_lock = threading.Lock()
_local = threading.local()


def configure(settings: Settings) -> Engine:
    """Создаёт движок и схему. Повторный вызов пересоздаёт подключение (нужно тестам)."""
    global _engine, _factory
    if _engine is not None:
        _engine.dispose()

    if settings.database_url:
        url: str | URL = settings.database_url
        is_sqlite = settings.database_url.startswith("sqlite")
    else:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        url = URL.create("sqlite", database=str(settings.db_path))
        is_sqlite = True

    if is_sqlite:
        engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

        @event.listens_for(engine, "connect")
        def _set_pragmas(dbapi_conn, _record):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()
    else:
        engine = create_engine(url, pool_pre_ping=True)

    from .models import Base  # импорт здесь, чтобы избежать цикла

    Base.metadata.create_all(engine)
    _add_missing_columns(engine, Base)
    _engine = engine
    _factory = sessionmaker(engine, expire_on_commit=False)
    return engine


def _add_missing_columns(engine: Engine, base) -> list[str]:  # noqa: ANN001
    """Доводит схему существующей базы до текущей модели: добавляет недостающие колонки.

    Достаточно для развития прототипа без потери собранных данных. Работает только для
    колонок, допускающих NULL; переименования и смену типов так не выполнить.
    """
    added: list[str] = []
    inspector = inspect(engine)
    with engine.begin() as conn:
        for table in base.metadata.sorted_tables:
            existing = {column["name"] for column in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in existing:
                    continue
                if not column.nullable:
                    raise RuntimeError(
                        f"В базе нет обязательной колонки {table.name}.{column.name}: автоматическое обновление "
                        "схемы невозможно. Перенесите данные вручную или начните с пустого каталога данных.")
                ddl_type = column.type.compile(dialect=engine.dialect)
                conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {ddl_type}'))
                added.append(f"{table.name}.{column.name}")
    return added


def get_engine() -> Engine:
    if _engine is None:
        raise RuntimeError("БД не сконфигурирована: вызовите db.configure(settings)")
    return _engine


def dispose() -> None:
    global _engine, _factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _factory = None


@contextmanager
def read_session() -> Iterator[Session]:
    if _factory is None:
        raise RuntimeError("БД не сконфигурирована")
    session = _factory()
    try:
        yield session
    finally:
        session.close()


@contextmanager
def write_session() -> Iterator[Session]:
    """Пишущая транзакция: фиксируется при выходе, откатывается при исключении."""
    if _factory is None:
        raise RuntimeError("БД не сконфигурирована")
    if getattr(_local, "writing", False):
        raise RuntimeError("Вложенная пишущая транзакция недопустима")
    with _write_lock:
        _local.writing = True
        session = _factory()
        try:
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()
            _local.writing = False
