import pytest
from sqlalchemy import text

from cbmonitor import audit, auth
from cbmonitor import db as database
from cbmonitor.evidence import SnapshotStore, sha256_hex

# ----------------------------------------------------------------------------- хранилище снимков


def test_snapshot_store_is_content_addressed_and_idempotent(tmp_path):
    store = SnapshotStore(tmp_path / "snap")
    body = b"<rss><channel><item><title>A</title></item></channel></rss>"
    sha, rel = store.put("feed", body, ".xml")
    assert sha == sha256_hex(body)
    assert rel == f"feed/{sha[:2]}/{sha}.xml"
    assert store.put("feed", body, ".xml") == (sha, rel)
    assert store.read(rel) == body  # байт в байт, без перекодирования
    assert store.verify(rel, sha) == {"ok": True, "exists": True, "expected": sha, "actual": sha}


def test_snapshot_tampering_and_loss_are_detected(tmp_path):
    store = SnapshotStore(tmp_path / "snap")
    sha, rel = store.put("page", b"<html>original</html>", ".html")
    store.resolve(rel).write_bytes(b"<html>edited</html>")
    check = store.verify(rel, sha)
    assert check["ok"] is False and check["exists"] is True and check["actual"] != sha
    store.resolve(rel).unlink()
    assert store.verify(rel, sha)["exists"] is False


def test_snapshot_store_rejects_paths_outside_root(tmp_path):
    store = SnapshotStore(tmp_path / "snap")
    (tmp_path / "secret.txt").write_text("x")
    with pytest.raises(ValueError):
        store.resolve("../secret.txt")
    assert store.verify("../secret.txt", "0" * 64)["ok"] is False
    with pytest.raises(ValueError):
        store.put("other", b"x", ".bin")


# ----------------------------------------------------------------------------- журнал аудита


def _three_entries():
    with database.write_session() as db:
        audit.append(db, actor="a", role="analyst", action="review.status", entity_type="event", entity_id=1,
                     payload={"from": "new", "to": "verified"})
        audit.append(db, actor="b", role="analyst", action="review.comment", entity_type="event", entity_id=1,
                     payload={"body": "проверено по первоисточнику"})
    with database.write_session() as db:
        audit.append(db, actor="c", role="supervisor", action="source.approve", entity_type="source", entity_id=7)


def test_audit_chain_verifies(app_db):
    _three_entries()
    with database.read_session() as db:
        result = audit.verify_chain(db)
    assert result["ok"] is True and result["count"] == 3 and len(result["head"]) == 64


def test_audit_detects_edited_entry(app_db):
    _three_entries()
    with database.write_session() as db:
        db.execute(text("UPDATE audit_log SET payload = :p WHERE id = 2"), {"p": '{"body":"подменено"}'})
    with database.read_session() as db:
        result = audit.verify_chain(db)
    assert result["ok"] is False and result["broken_at"] == 2
    assert "изменена" in result["reason"]


def test_audit_detects_deleted_entry(app_db):
    _three_entries()
    with database.write_session() as db:
        db.execute(text("DELETE FROM audit_log WHERE id = 2"))
    with database.read_session() as db:
        result = audit.verify_chain(db)
    assert result["ok"] is False and result["broken_at"] == 3
    assert "удалена" in result["reason"]


def test_nested_write_sessions_are_rejected(app_db):
    with database.write_session():
        with pytest.raises(RuntimeError):
            with database.write_session():
                pass


# ----------------------------------------------------------------------------- доступ


def test_password_hash_roundtrip():
    stored = auth.hash_password("correct horse battery")
    assert stored.startswith("scrypt$") and "correct" not in stored
    assert auth.verify_password("correct horse battery", stored)
    assert not auth.verify_password("wrong", stored)
    assert not auth.verify_password("x", None)
    assert not auth.verify_password("x", "plain-text")
    assert auth.hash_password("correct horse battery") != stored  # соль случайна


def test_role_matrix_separates_duties():
    perms = auth.permissions_for
    assert "review:write" not in perms("viewer")
    assert "followup:read" not in perms("viewer")
    assert "review:write" in perms("analyst") and "followup:escalate" in perms("analyst")
    assert "decision:read" not in perms("analyst") and "sources:approve" not in perms("analyst")
    assert {"decision:read", "decision:write", "sources:approve", "audit:read"} <= perms("supervisor")
    # администратор ведёт реестр и учётки, но не видит решений и не проверяет карточки
    assert "sources:manage" in perms("admin") and "users:manage" in perms("admin")
    assert not {"decision:read", "decision:write", "review:write", "sources:approve"} & perms("admin")
    assert perms("unknown") == frozenset()


def test_user_creation_rules_and_sessions(app_db):
    with database.write_session() as db:
        with pytest.raises(ValueError):
            auth.create_user(db, "ivanov", "Иванов", "analyst", "short")
        with pytest.raises(ValueError):
            auth.create_user(db, "ivanov", "Иванов", "chief", "long-enough-password")
        with pytest.raises(ValueError):
            auth.create_user(db, "bad name!", "Иванов", "analyst", "long-enough-password")
        user = auth.create_user(db, "Ivanov", "Иванов И. И.", "analyst", "long-enough-password")
        assert user.username == "ivanov"
        with pytest.raises(ValueError):
            auth.create_user(db, "ivanov", "Дубль", "analyst", "long-enough-password")
        token = auth.create_session(db, user, hours=1)
    with database.read_session() as db:
        assert auth.authenticate(db, "ivanov", "long-enough-password").id == user.id
        assert auth.authenticate(db, "ivanov", "nope") is None
        assert auth.authenticate(db, "ghost", "whatever-password") is None
        assert auth.authenticate(db, "demo.analyst", "") is None  # у демо-учёток пароля нет
        assert auth.resolve_session(db, token).username == "ivanov"
        assert auth.resolve_session(db, "forged") is None
        assert auth.resolve_session(db, None) is None
    with database.write_session() as db:
        auth.destroy_session(db, token)
    with database.read_session() as db:
        assert auth.resolve_session(db, token) is None


def test_login_throttle_locks_after_repeated_failures():
    throttle = auth.LoginThrottle()
    for _ in range(auth.LoginThrottle.MAX_FAILURES - 1):
        throttle.failure("u")
    assert throttle.blocked_for("u") == 0
    throttle.failure("u")
    assert throttle.blocked_for("u") > 0
    throttle.success("u")
    assert throttle.blocked_for("u") == 0
