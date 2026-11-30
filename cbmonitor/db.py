"""Подключение к БД и транзакции.

Поддерживаются SQLite (запуск одним процессом, разработка, тесты) и PostgreSQL (раздельные
сервисы в Docker).

Пишущие транзакции сериализованы. Это гарантирует, что хеш-цепочка журнала аудита не
разветвится: каждая пишущая транзакция видит последнюю зафиксированную запись журнала.
Внутри процесса порядок держит блокировка потоков, между процессами — сама база:

- PostgreSQL: транзакционная advisory-блокировка ``pg_advisory_xact_lock`` в начале записи;
- SQLite: транзакция записи открывается как ``BEGIN IMMEDIATE`` (блокировка файла базы).
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import URL, Connection, Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from .config import Settings

# ключи advisory-блокировок PostgreSQL (произвольные, но постоянные числа)
WRITE_LOCK_KEY = 0x43424D01   # «CBM» + 1: любая пишущая транзакция
SCHEMA_LOCK_KEY = 0x43424D02  # создание и доводка схемы при одновременном старте сервисов

_WRITE_OPTION = "cbm_write"  # метка соединения пишущей транзакции

_engine: Engine | None = None
_factory: sessionmaker[Session] | None = None
_write_lock = threading.Lock()
_local = threading.local()


def database_url(settings: Settings) -> str | URL:
    if settings.database_url:
        return settings.database_url
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    return URL.create("sqlite", database=str(settings.db_path))


def describe(settings: Settings) -> str:
    """Адрес базы для вывода в консоль — без пароля."""
    url = database_url(settings)
    return make_url(url).render_as_string(hide_password=True)


def configure(settings: Settings) -> Engine:
    """Создаёт движок и схему. Повторный вызов пересоздаёт подключение (нужно тестам)."""
    global _engine, _factory
    if _engine is not None:
        _engine.dispose()

    url = database_url(settings)
    backend = make_url(url).get_backend_name()
    if backend == "sqlite":
        engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

        @event.listens_for(engine, "connect")
        def _set_pragmas(dbapi_conn, _record):  # noqa: ANN001
            # транзакциями управляем сами (см. _begin): штатный режим драйвера не умеет BEGIN IMMEDIATE
            dbapi_conn.isolation_level = None
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()

        @event.listens_for(engine, "begin")
        def _begin(conn: Connection) -> None:
            # пишущая транзакция сразу берёт блокировку записи: два процесса не начнут запись одновременно
            conn.exec_driver_sql("BEGIN IMMEDIATE" if conn.get_execution_options().get(_WRITE_OPTION) else "BEGIN")
    elif backend == "postgresql":
        engine = create_engine(url, pool_pre_ping=True, pool_size=10, max_overflow=20)
    else:
        raise RuntimeError(f"Неподдерживаемая СУБД: {backend}. Поддерживаются SQLite и PostgreSQL.")

    from .models import Base  # импорт здесь, чтобы избежать цикла

    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            # сервисы стартуют одновременно: схему создаёт и доводит кто-то один, остальные ждут
            conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SCHEMA_LOCK_KEY})
        Base.metadata.create_all(conn)
        _add_missing_columns(conn, Base)
    _engine = engine
    _factory = sessionmaker(engine, expire_on_commit=False)
    return engine


def _add_missing_columns(conn: Connection, base) -> list[str]:  # noqa: ANN001
    """Доводит схему существующей базы до текущей модели: добавляет недостающие колонки.

    Достаточно для развития прототипа без потери собранных данных. Работает только для
    колонок, допускающих NULL; переименования и смену типов так не выполнить.
    """
    added: list[str] = []
    inspector = inspect(conn)
    for table in base.metadata.sorted_tables:
        existing = {column["name"] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing:
                continue
            if not column.nullable:
                raise RuntimeError(
                    f"В базе нет обязательной колонки {table.name}.{column.name}: автоматическое обновление "
                    "схемы невозможно. Перенесите данные вручную или начните с пустого каталога данных.")
            ddl_type = column.type.compile(dialect=conn.dialect)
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


def ping() -> bool:
    """Доступна ли база (для проверок готовности сервисов)."""
    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:  # noqa: BLE001
        return False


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
            # соединение открывается сразу и с меткой записи: SQLite начнёт его с BEGIN IMMEDIATE
            conn = session.connection(execution_options={_WRITE_OPTION: True})
            if conn.dialect.name == "postgresql":
                # блокировка до конца транзакции: запись из других сервисов ждёт её фиксации
                conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": WRITE_LOCK_KEY})
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()
            _local.writing = False
