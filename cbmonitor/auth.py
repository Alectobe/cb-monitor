"""Доступ: пользователи, роли, пароли, сессии.

Ролевая модель разделяет обязанности:
  viewer      — читает ленту и происхождение материалов;
  analyst     — проверяет карточки, комментирует, правит классификацию, собирает подборки,
                передаёт карточку на рассмотрение;
  supervisor  — всё, что аналитик, плюс отметка о решении, утверждение источников, журнал аудита;
  admin       — ведёт реестр источников и учётные записи, запускает сбор; содержательных
                решений не видит и карточки не проверяет.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .models import SessionToken, User
from .timeutil import utcnow

ROLES: dict[str, str] = {
    "viewer": "Читатель",
    "analyst": "Аналитик",
    "supervisor": "Руководитель",
    "admin": "Администратор",
}

_ANALYST = {
    "feed:read", "sources:read", "history:read", "review:write", "collections:write", "export",
    "followup:read", "followup:escalate",
}
PERMISSIONS: dict[str, frozenset[str]] = {
    "viewer": frozenset({"feed:read", "sources:read"}),
    "analyst": frozenset(_ANALYST),
    "supervisor": frozenset(_ANALYST | {"decision:read", "decision:write", "sources:approve", "audit:read"}),
    "admin": frozenset({"feed:read", "sources:read", "history:read", "sources:manage", "collect:run",
                        "users:manage", "audit:read"}),
}

DEMO_USERS = (
    ("demo.analyst", "Аналитик (демо)", "analyst"),
    ("demo.analyst2", "Второй аналитик (демо)", "analyst"),
    ("demo.supervisor", "Руководитель (демо)", "supervisor"),
    ("demo.admin", "Администратор (демо)", "admin"),
    ("demo.viewer", "Читатель (демо)", "viewer"),
)

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2 ** 14, 8, 1
MIN_PASSWORD_LENGTH = 10


def permissions_for(role: str) -> frozenset[str]:
    return PERMISSIONS.get(role, frozenset())


# ----------------------------------------------------------------------------- пароли


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(derived)}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        scheme, n, r, p, salt_b64, hash_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        salt, expected = base64.b64decode(salt_b64), base64.b64decode(hash_b64)
        derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=int(n), r=int(r), p=int(p),
                                 dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(derived, expected)


# ----------------------------------------------------------------------------- защита от перебора


class LoginThrottle:
    """После пяти неудачных попыток вход для учётной записи блокируется на 60 секунд."""

    MAX_FAILURES = 5
    LOCK_SECONDS = 60

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, tuple[int, float]] = {}

    def blocked_for(self, key: str) -> int:
        with self._lock:
            failures, until = self._state.get(key, (0, 0.0))
            remaining = until - time.monotonic()
            return int(remaining) + 1 if remaining > 0 else 0

    def failure(self, key: str) -> None:
        with self._lock:
            failures, until = self._state.get(key, (0, 0.0))
            failures += 1
            if failures >= self.MAX_FAILURES:
                self._state[key] = (0, time.monotonic() + self.LOCK_SECONDS)
            else:
                self._state[key] = (failures, until)

    def success(self, key: str) -> None:
        with self._lock:
            self._state.pop(key, None)


throttle = LoginThrottle()


# ----------------------------------------------------------------------------- пользователи и сессии


def create_user(db: Session, username: str, display_name: str, role: str, password: str | None,
                is_demo: bool = False) -> User:
    username = username.strip().lower()
    if not username or len(username) > 64 or not all(ch.isalnum() or ch in "._-" for ch in username):
        raise ValueError("Логин: латинские буквы, цифры, точка, дефис, подчёркивание")
    if role not in ROLES:
        raise ValueError(f"Неизвестная роль: {role}")
    if password is not None and len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Пароль не короче {MIN_PASSWORD_LENGTH} символов")
    if db.scalar(select(User.id).where(User.username == username)) is not None:
        raise ValueError(f"Пользователь {username} уже существует")
    user = User(
        username=username, display_name=display_name.strip() or username, role=role,
        password_hash=hash_password(password) if password else None, is_demo=is_demo,
    )
    db.add(user)
    db.flush()
    return user


def ensure_demo_users(db: Session) -> int:
    """Создаёт демонстрационные учётные записи без пароля (вход только в демо-режиме)."""
    created = 0
    for username, name, role in DEMO_USERS:
        if db.scalar(select(User.id).where(User.username == username)) is None:
            create_user(db, username, name, role, password=None, is_demo=True)
            created += 1
    return created


def authenticate(db: Session, username: str, password: str) -> User | None:
    user = db.scalar(select(User).where(User.username == username.strip().lower()))
    if user is None or not user.is_active:
        # выравниваем время ответа, чтобы по нему нельзя было узнать о существовании логина
        verify_password(password, "scrypt$16384$8$1$AAAAAAAAAAAAAAAAAAAAAA==$" + _b64(b"\0" * 32))
        return None
    return user if verify_password(password, user.password_hash) else None


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(db: Session, user: User, hours: int) -> str:
    now = utcnow()
    token = secrets.token_urlsafe(32)
    db.execute(delete(SessionToken).where(SessionToken.expires_at < now))
    db.add(SessionToken(token_hash=_token_hash(token), user_id=user.id, created_at=now,
                        expires_at=now + timedelta(hours=hours)))
    user.last_login_at = now
    db.flush()
    return token


def resolve_session(db: Session, token: str | None) -> User | None:
    if not token:
        return None
    row = db.scalar(select(SessionToken).where(SessionToken.token_hash == _token_hash(token)))
    if row is None or row.expires_at < utcnow():
        return None
    user = row.user
    return user if user and user.is_active else None


def destroy_session(db: Session, token: str | None) -> None:
    if token:
        db.execute(delete(SessionToken).where(SessionToken.token_hash == _token_hash(token)))
