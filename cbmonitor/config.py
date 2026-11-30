"""Настройки приложения.

Все параметры задаются переменными окружения ``CBM_*`` либо файлом ``.env`` в корне проекта
(переменные окружения имеют приоритет над файлом).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
APP_NAME = "ЦБ-Монитор"


def load_dotenv(path: Path) -> None:
    """Минимальный загрузчик .env: строки KEY=VALUE, без подстановок."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on", "да"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name) or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name) or default)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    base_dir: Path
    data_dir: Path
    database_url: str
    registry_path: Path
    taxonomy_path: Path
    host: str
    port: int
    demo_mode: bool
    # сбор
    scheduler_enabled: bool
    scheduler_tick_seconds: int
    default_poll_minutes: int
    max_item_age_days: int
    user_agent: str
    http_timeout_seconds: float
    http_max_bytes: int
    host_min_interval_seconds: float
    fetch_workers: int
    allow_private_hosts: bool
    # копии первоисточников
    page_capture_enabled: bool
    page_capture_per_run: int
    page_capture_max_age_days: int
    # доступ
    session_hours: int
    # представление
    preferred_languages: tuple[str, ...]
    # ИИ-аннотации (необязательно)
    llm_provider: str
    llm_model: str
    llm_per_run: int
    llm_min_priority: str
    llm_fallbacks: bool
    # раздельные сервисы (Docker): адреса внутренних API и общий служебный токен
    collector_url: str = ""
    annotator_url: str = ""
    service_token: str = ""
    service_token_file: str = ""

    @property
    def db_path(self) -> Path:
        return self.data_dir / "cbmonitor.db"

    @property
    def snapshots_dir(self) -> Path:
        return self.data_dir / "snapshots"


@lru_cache
def get_settings() -> Settings:
    load_dotenv(BASE_DIR / ".env")
    data_dir = Path(_env("CBM_DATA_DIR") or (BASE_DIR / "data")).expanduser().resolve()
    langs = tuple(x.strip().lower() for x in _env("CBM_PREFERRED_LANGUAGES", "ru,en").split(",") if x.strip())
    return Settings(
        base_dir=BASE_DIR,
        data_dir=data_dir,
        database_url=_env("CBM_DATABASE_URL"),
        registry_path=Path(_env("CBM_REGISTRY") or (BASE_DIR / "config" / "sources.yaml")).resolve(),
        taxonomy_path=Path(_env("CBM_TAXONOMY") or (BASE_DIR / "config" / "taxonomy.yaml")).resolve(),
        host=_env("CBM_HOST", "127.0.0.1"),
        port=_env_int("CBM_PORT", 8000),
        demo_mode=_env_bool("CBM_DEMO_MODE", False),
        scheduler_enabled=_env_bool("CBM_SCHEDULER", True),
        scheduler_tick_seconds=_env_int("CBM_SCHEDULER_TICK_SECONDS", 30),
        default_poll_minutes=_env_int("CBM_DEFAULT_POLL_MINUTES", 30),
        max_item_age_days=_env_int("CBM_MAX_ITEM_AGE_DAYS", 60),
        user_agent=_env("CBM_USER_AGENT", "CBMonitor/0.1 (central bank publications monitor)"),
        http_timeout_seconds=_env_float("CBM_HTTP_TIMEOUT", 30.0),
        http_max_bytes=_env_int("CBM_HTTP_MAX_BYTES", 15_000_000),
        host_min_interval_seconds=_env_float("CBM_HOST_MIN_INTERVAL", 1.0),
        fetch_workers=_env_int("CBM_FETCH_WORKERS", 6),
        allow_private_hosts=_env_bool("CBM_ALLOW_PRIVATE_HOSTS", False),
        page_capture_enabled=_env_bool("CBM_PAGE_CAPTURE", True),
        page_capture_per_run=_env_int("CBM_PAGE_CAPTURE_PER_RUN", 40),
        page_capture_max_age_days=_env_int("CBM_PAGE_CAPTURE_MAX_AGE_DAYS", 14),
        session_hours=_env_int("CBM_SESSION_HOURS", 12),
        preferred_languages=langs or ("ru", "en"),
        llm_provider=_env("CBM_LLM_PROVIDER").lower(),
        llm_model=_env("CBM_LLM_MODEL", "claude-opus-5-5"),
        llm_per_run=_env_int("CBM_LLM_PER_RUN", 25),
        llm_min_priority=min_priority if (min_priority := _env("CBM_LLM_MIN_PRIORITY", "medium").lower())
        in ("high", "medium", "low") else "medium",
        llm_fallbacks=_env_bool("CBM_LLM_FALLBACKS", True),
        collector_url=_env("CBM_COLLECTOR_URL").rstrip("/"),
        annotator_url=_env("CBM_ANNOTATOR_URL").rstrip("/"),
        service_token=_env("CBM_SERVICE_TOKEN") or read_secret(_env("CBM_SERVICE_TOKEN_FILE")),
        service_token_file=_env("CBM_SERVICE_TOKEN_FILE"),
    )


def read_secret(path: str) -> str:
    """Секрет из файла (как у Docker secrets): пустая строка, если файла нет."""
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def ensure_secret(path: str) -> bool:
    """Создаёт файл со случайным секретом, если его ещё нет. True — если создан сейчас."""
    import secrets

    target = Path(path)
    if read_secret(path):
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(secrets.token_urlsafe(32), encoding="utf-8")
    try:
        target.chmod(0o600)
    except OSError:
        pass
    return True
