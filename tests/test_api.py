"""Тесты HTTP API: права доступа, работа аналитика, реестр, доказательства, экспорт."""
import csv
import dataclasses
import hashlib
import io
import json
import time
import zipfile
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from cbmonitor import auth
from cbmonitor import db as database
from cbmonitor.api import create_app
from cbmonitor.models import AuditLog, Event, Item, Snapshot, Source

from .conftest import ALL_FEEDS, BOJ_EN, FRB_ALL, FRB_MONETARY, hours_ago

HDR = {"x-cbm-request": "1"}
FOMC_URL = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm"
FOMC = {"title": "Federal Reserve issues FOMC statement", "link": FOMC_URL, "guid": FOMC_URL}
APPROVAL = {
    "title": "Federal Reserve Board announces approval of application by Example Bancorp",
    "link": "https://www.federalreserve.gov/newsevents/pressreleases/orders20261109a.htm",
    "description": "The Board approved the application under the Bank Holding Company Act.",
}
MONEY = {"title": "Money Stock (Oct.)", "link": "https://www.boj.or.jp/en/statistics/money/ms/ms2610.pdf"}


@pytest.fixture()
def api(settings, routes):
    for url in ALL_FEEDS:
        routes.feed(url, [])
    app = create_app(settings, scheduler=False, transport=httpx.MockTransport(routes))
    with TestClient(app, headers=HDR) as anonymous:
        def as_(username: str) -> TestClient:
            client = TestClient(app, headers=HDR)
            response = client.post("/api/auth/demo-login", json={"username": username})
            assert response.status_code == 200, response.text
            return client

        def seed() -> None:
            routes.feed(FRB_ALL, [{**FOMC, "pubDate": hours_ago(5)}, {**APPROVAL, "pubDate": hours_ago(30)}])
            routes.feed(FRB_MONETARY, [{**FOMC, "pubDate": hours_ago(5)}])
            routes.feed(BOJ_EN, [{**MONEY, "pubDate": hours_ago(50)}])
            summary = app.state.collector.run_once(force=True, pages=False)
            assert summary["items_new"] == 4 and summary["error"] == 0

        yield SimpleNamespace(app=app, anonymous=anonymous, as_=as_, seed=seed, routes=routes,
                              collector=app.state.collector, settings=settings)


def event_id(client, title_part: str) -> int:
    items = client.get("/api/events", params={"q": title_part}).json()["items"]
    assert len(items) == 1, [i["title"] for i in items]
    return items[0]["id"]


# ----------------------------------------------------------------------------- вход и защита


def test_anonymous_sees_nothing_but_demo_accounts(api):
    api.seed()
    c = api.anonymous
    assert c.get("/api/events").status_code == 401
    assert c.get("/api/meta").status_code == 401
    assert c.get("/api/snapshots/1/raw").status_code == 401
    me = c.get("/api/auth/me").json()
    assert me["user"] is None and me["demo_mode"] is True
    assert {u["username"] for u in me["demo_users"]} == {u[0] for u in auth.DEMO_USERS}


def test_state_changing_requests_need_custom_header(api):
    api.seed()
    client = api.as_("demo.analyst")
    eid = event_id(client, "FOMC")
    response = client.post(f"/api/events/{eid}/review", json={"status": "verified"}, headers={"x-cbm-request": ""})
    assert response.status_code == 403
    assert client.get(f"/api/events/{eid}").json()["review"]["status"] == "new"


def test_security_headers_and_static_types(api):
    c = api.anonymous
    page = c.get("/")
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    csp = page.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp and "frame-ancestors 'none'" in csp
    assert page.headers["x-content-type-options"] == "nosniff" and page.headers["referrer-policy"] == "no-referrer"
    assert c.get("/static/styles.css").headers["content-type"].startswith("text/css")
    assert c.get("/static/js/main.js").headers["content-type"].startswith("text/javascript")
    assert c.get("/api/auth/me").headers["cache-control"] == "no-store"


def test_password_login_logout_and_throttle(api):
    auth.throttle._state.clear()
    with database.write_session() as db:
        auth.create_user(db, "petrova", "Петрова А. С.", "analyst", "a-long-test-passphrase")
    client = TestClient(api.app, headers=HDR)
    assert client.post("/api/auth/login", json={"username": "petrova", "password": "wrong"}).status_code == 401
    ok = client.post("/api/auth/login", json={"username": "Petrova", "password": "a-long-test-passphrase"})
    assert ok.status_code == 200 and ok.json()["user"]["role"] == "analyst"
    assert "httponly" in ok.headers["set-cookie"].lower() and "samesite=strict" in ok.headers["set-cookie"].lower()
    assert client.get("/api/events").status_code == 200
    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/events").status_code == 401

    other = TestClient(api.app, headers=HDR)
    for _ in range(auth.LoginThrottle.MAX_FAILURES):
        assert other.post("/api/auth/login", json={"username": "petrova", "password": "nope"}).status_code == 401
    locked = other.post("/api/auth/login", json={"username": "petrova", "password": "a-long-test-passphrase"})
    assert locked.status_code == 429
    auth.throttle._state.clear()
    with database.read_session() as db:
        actions = [a for a in db.scalars(select(AuditLog.action))]
    assert actions.count("auth.login_failed") == 1 + auth.LoginThrottle.MAX_FAILURES and "auth.login" in actions


def test_demo_login_is_off_outside_demo_mode(settings, routes):
    app = create_app(dataclasses.replace(settings, demo_mode=False), scheduler=False, transport=httpx.MockTransport(routes))
    with TestClient(app, headers=HDR) as client:
        assert client.post("/api/auth/demo-login", json={"username": "demo.analyst"}).status_code == 404
        me = client.get("/api/auth/me").json()
        assert me["demo_mode"] is False and me["demo_users"] == []


# ----------------------------------------------------------------------------- лента


def test_feed_filters_search_sort_and_facets(api):
    api.seed()
    client = api.as_("demo.viewer")
    feed = client.get("/api/events").json()
    assert feed["total"] == 3
    assert [c["title"] for c in feed["items"]] == [FOMC["title"], APPROVAL["title"], MONEY["title"]]
    fomc = feed["items"][0]
    assert fomc["priority"]["level"] == "high" and fomc["doc_type"]["code"] == "policy_decision"
    assert fomc["item_count"] == 2 and fomc["source_count"] == 2
    assert fomc["institution"]["short"] == "ФРС" and fomc["institution"]["country"] == "США"
    assert fomc["reliability"] == {"class": "A", "label": "Первичный официальный источник", "flags": 0}
    assert {t["code"] for t in fomc["topics"]} >= {"monetary_policy"}
    assert fomc["review"]["status"] == "new"

    def titles(**params):
        return [c["title"] for c in client.get("/api/events", params=params).json()["items"]]

    assert titles(priority="high") == [FOMC["title"]]
    assert titles(country="JP") == [MONEY["title"]]
    assert titles(region="Северная Америка", doc_type="press_release") == [APPROVAL["title"]]
    assert titles(topic="statistics_data") == [MONEY["title"]]
    assert titles(q="example bancorp") == [APPROVAL["title"]]
    assert titles(q="банк японии") == [MONEY["title"]]          # поиск по русскому названию института
    assert titles(has_duplicates="true") == [FOMC["title"]]
    assert titles(sort="time_asc")[0] == MONEY["title"]
    assert titles(**{"from": hours_ago(12).isoformat()}) == [FOMC["title"]]
    assert titles(**{"to": hours_ago(40).isoformat()}) == [MONEY["title"]]
    assert titles(q="nothing-matches-this") == []
    assert client.get("/api/events", params={"from": "not-a-date"}).status_code == 400

    facets = client.get("/api/events/facets", params={"country": "US"}).json()
    assert facets["priority"] == {"high": 1, "medium": 1}
    assert facets["country"] == {"US": 2, "JP": 1}  # собственный фильтр на свой фасет не влияет
    assert facets["topic"]["monetary_policy"] == 1

    meta = client.get("/api/meta").json()
    assert {t["code"] for t in meta["topics"]} >= {"monetary_policy", "russia_related"}
    assert "followup_states" not in meta
    stats = client.get("/api/stats").json()
    assert stats["events_total"] == 3 and stats["unreviewed"] == 3 and stats["high_unreviewed"] == 1


def test_card_detail_explains_classification_and_origin(api):
    api.seed()
    client = api.as_("demo.analyst")
    card = client.get(f"/api/events/{event_id(client, 'FOMC')}").json()
    cls = card["classification"]
    assert "FOMC statement" in cls["doc_type_basis"]
    topic = next(t for t in cls["topics"] if t["code"] == "monetary_policy")
    assert any(m["fragment"] == "FOMC" and m["field"] == "title" for m in topic["matches"])
    labels = [r["label"] for r in cls["priority_reasons"]]
    assert "Тип документа: Решение по ДКП" in labels and "Системная значимость института" in labels
    assert sum(r["points"] for r in cls["priority_reasons"]) == cls["auto_priority"]["score"] == 80
    assert card["highlights"]["title"]  # позиции совпадений для подсветки
    start, end = card["highlights"]["title"][0]
    assert card["title"][start:end]
    assert len(card["items"]) == 2 and sum(i["is_primary"] for i in card["items"]) == 1
    for item in card["items"]:
        evidence = item["evidence"]
        assert len(evidence["snapshot"]["sha256"]) == 64 and evidence["fetch"]["http_status"] == 200
        assert "<title>Federal Reserve issues FOMC statement</title>" in evidence["raw_fragment"]
    assert {i["link"]["reason"] for i in card["items"]} == {"first", "url"}
    assert all(c["ok"] for c in card["reliability_checks"] if c["counts"])
    assert card["history"] == [] and card["comments"] == []


# ----------------------------------------------------------------------------- проверка аналитиком


def test_review_workflow_is_audited(api):
    api.seed()
    analyst = api.as_("demo.analyst")
    eid = event_id(analyst, "FOMC")
    card = analyst.post(f"/api/events/{eid}/review", json={"status": "in_review"}).json()
    assert card["review"]["status"] == "in_review" and card["review"]["by"] == "Аналитик (демо)"
    card = analyst.post(f"/api/events/{eid}/review",
                        json={"status": "verified", "comment": "Сверено с текстом на сайте ФРС."}).json()
    assert card["review"]["status"] == "verified" and card["review"]["comment_count"] == 1
    assert card["comments"][0]["body"] == "Сверено с текстом на сайте ФРС."
    assert [h["action"] for h in card["history"]] == ["review.comment", "review.status", "review.status"]

    rejected = analyst.post(f"/api/events/{eid}/review", json={"status": "rejected"})
    assert rejected.status_code == 400 and "причину" in rejected.json()["detail"]
    assert analyst.post(f"/api/events/{eid}/review", json={"status": "bogus"}).status_code == 400
    assert analyst.post(f"/api/events/{eid}/comments", json={"body": "   "}).status_code == 400
    assert analyst.post("/api/events/99999/review", json={"status": "verified"}).status_code == 404

    listed = analyst.get("/api/events", params={"status": "verified"}).json()["items"]
    assert [c["id"] for c in listed] == [eid] and listed[0]["review"]["last_comment"]["by"] == "Аналитик (демо)"

    supervisor = api.as_("demo.supervisor")
    assert supervisor.get("/api/audit/verify").json()["ok"] is True
    log = supervisor.get("/api/audit", params={"entity_type": "event", "entity_id": eid}).json()
    assert log["total"] == 3
    status_entry = next(r for r in log["items"] if r["action"] == "review.status" and r["payload"]["to"] == "verified")
    assert status_entry["payload"]["from"] == "in_review" and status_entry["actor"] == "Аналитик (демо) (demo.analyst)"


def test_viewer_is_read_only_and_admin_does_not_review(api):
    api.seed()
    viewer, admin = api.as_("demo.viewer"), api.as_("demo.admin")
    eid = event_id(viewer, "FOMC")
    for client in (viewer, admin):
        assert client.post(f"/api/events/{eid}/review", json={"status": "verified"}).status_code == 403
        assert client.post(f"/api/events/{eid}/comments", json={"body": "x"}).status_code == 403
        assert client.post(f"/api/events/{eid}/priority", json={"level": "low", "reason": "x"}).status_code == 403
        assert client.post(f"/api/events/{eid}/followup/escalate", json={"note": "x"}).status_code == 403
        assert client.get("/api/export").status_code == 403
        assert client.get("/api/collections").status_code == 403
    assert viewer.get("/api/audit").status_code == 403
    assert "history" not in viewer.get(f"/api/events/{eid}").json()
    assert viewer.get(f"/api/events/{eid}").json()["review"]["status"] == "new"


def test_followup_mark_and_decision_are_visible_only_with_rights(api):
    api.seed()
    analyst, supervisor = api.as_("demo.analyst"), api.as_("demo.supervisor")
    viewer, admin = api.as_("demo.viewer"), api.as_("demo.admin")
    eid = event_id(analyst, "FOMC")

    assert analyst.post(f"/api/events/{eid}/followup/escalate", json={"note": ""}).status_code == 400
    card = analyst.post(f"/api/events/{eid}/followup/escalate",
                        json={"note": "Решение расходится с ожиданиями рынка."}).json()
    assert card["followup"]["state"] == "escalated" and "decision" not in card
    assert analyst.post(f"/api/events/{eid}/followup/decision", json={"text": "x"}).status_code == 403

    decided = supervisor.post(f"/api/events/{eid}/followup/decision",
                              json={"text": "Включить в еженедельный доклад руководству."}).json()
    assert decided["followup"]["state"] == "considered"
    assert decided["decision"]["text"] == "Включить в еженедельный доклад руководству."
    assert decided["decision"]["by"] == "Руководитель (демо)"

    for client, has_followup in ((analyst, True), (viewer, False), (admin, False)):
        for payload in (client.get(f"/api/events/{eid}").json(), client.get("/api/events").json()["items"][0]):
            assert "decision" not in payload
            assert ("followup" in payload) is has_followup
        assert "еженедельный доклад" not in client.get(f"/api/events/{eid}").text
    assert analyst.get(f"/api/events/{eid}").json()["followup"]["state"] == "considered"
    assert viewer.get("/api/events", params={"followup": "considered"}).status_code == 403
    assert [c["id"] for c in analyst.get("/api/events", params={"followup": "considered"}).json()["items"]] == [eid]
    assert "followup_states" in analyst.get("/api/meta").json()

    # текст решения не попадает и в журнал аудита — только отпечаток
    log_text = supervisor.get("/api/audit").text
    assert "еженедельный доклад" not in log_text and "followup.decision" in log_text
    # снять отметку «рассмотрено» может только руководитель
    assert analyst.post(f"/api/events/{eid}/followup/clear").status_code == 403
    cleared = supervisor.post(f"/api/events/{eid}/followup/clear").json()
    assert cleared["followup"]["state"] == "none" and cleared["decision"]["text"] is None


def test_manual_corrections_keep_reason_and_survive_recollection(api):
    api.seed()
    analyst = api.as_("demo.analyst")
    eid = event_id(analyst, "Example Bancorp")
    assert analyst.post(f"/api/events/{eid}/priority", json={"level": "high"}).status_code == 400  # без основания
    card = analyst.post(f"/api/events/{eid}/priority",
                        json={"level": "high", "reason": "Банк входит в перечень отслеживаемых."}).json()
    assert card["priority"] == {"level": "high", "label": "Высокий", "origin": "analyst", "score": 45, "auto": "medium"}

    card = analyst.post(f"/api/events/{eid}/topics", json={
        "add": ["resolution_crisis"], "remove": ["banking_regulation"], "reason": "Сделка — часть санации."}).json()
    topics = {t["code"]: t for t in card["classification"]["topics"]}
    assert topics["resolution_crisis"]["origin"] == "analyst" and topics["resolution_crisis"]["reason"] == "Сделка — часть санации."
    assert topics["banking_regulation"]["removed"] is True
    assert [t["code"] for t in card["topics"]] == ["resolution_crisis"]
    assert analyst.post(f"/api/events/{eid}/topics", json={"add": ["no_such_topic"], "reason": "x"}).status_code == 400

    card = analyst.post(f"/api/events/{eid}/doc-type", json={"code": "enforcement", "reason": "Это предписание."}).json()
    assert card["doc_type"]["code"] == "enforcement" and card["doc_type"]["origin"] == "analyst"

    # источник правит текст → материал переклассифицируется, но правки аналитика остаются
    api.routes.feed(FRB_ALL, [{**FOMC, "pubDate": hours_ago(5)},
                              {**APPROVAL, "description": "The Board approved the application. Updated.", "pubDate": hours_ago(30)}])
    assert api.collector.run_once(force=True, pages=False)["items_updated"] == 1
    card = analyst.get(f"/api/events/{eid}").json()
    assert card["priority"]["level"] == "high" and card["priority"]["origin"] == "analyst"
    assert card["doc_type"]["code"] == "enforcement"
    assert [t["code"] for t in card["topics"]] == ["resolution_crisis"]
    assert card["items"][0]["revisions"][0]["summary"].endswith("Bank Holding Company Act.")

    reset = analyst.post(f"/api/events/{eid}/priority", json={"level": None}).json()
    assert reset["priority"]["origin"] == "auto" and reset["priority"]["level"] == reset["priority"]["auto"]


def test_split_is_not_undone_by_next_collection_and_merge_restores(api):
    api.seed()
    analyst = api.as_("demo.analyst")
    eid = event_id(analyst, "FOMC")
    analyst.post(f"/api/events/{eid}/comments", json={"body": "Комментарий к объединённой карточке."})
    card = analyst.get(f"/api/events/{eid}").json()
    secondary = next(i for i in card["items"] if not i["is_primary"])
    result = analyst.post(f"/api/events/{eid}/split", json={"item_id": secondary["id"]}).json()
    new_id = result["new_event_id"]
    assert len(result["event"]["items"]) == 1 and new_id != eid
    assert analyst.get("/api/events").json()["total"] == 4
    assert analyst.post(f"/api/events/{eid}/split", json={"item_id": result["event"]["items"][0]["id"]}).status_code == 400

    api.routes.feed(FRB_ALL, [{**FOMC, "pubDate": hours_ago(5)}, {**APPROVAL, "pubDate": hours_ago(30)},
                              {"title": "One more release", "link": "https://www.federalreserve.gov/more.htm", "pubDate": hours_ago(1)}])
    api.collector.run_once(force=True, pages=False)
    assert analyst.get("/api/events").json()["total"] == 5  # выделенный материал обратно не склеился

    merged = analyst.post(f"/api/events/{new_id}/merge", json={"target_id": eid}).json()
    assert merged["id"] == eid and len(merged["items"]) == 2 and merged["review"]["comment_count"] == 1
    assert analyst.get(f"/api/events/{new_id}").status_code == 404
    assert analyst.post(f"/api/events/{eid}/merge", json={"target_id": eid}).status_code == 400
    assert {h["action"] for h in merged["history"]} >= {"event.split", "event.merge"}


# ----------------------------------------------------------------------------- доказательства


def test_evidence_can_be_downloaded_and_verified(api):
    api.seed()
    viewer = api.as_("demo.viewer")
    card = viewer.get(f"/api/events/{event_id(viewer, 'Money Stock')}").json()
    item = card["items"][0]
    snapshot = item["evidence"]["snapshot"]

    check = viewer.get(f"/api/items/{item['id']}/verify").json()
    assert check["ok"] is True and check["snapshot"]["ok"] and check["fragment"]["ok"]

    raw = viewer.get(f"/api/snapshots/{snapshot['id']}/raw")
    assert raw.status_code == 200
    assert hashlib.sha256(raw.content).hexdigest() == snapshot["sha256"]
    assert raw.headers["content-type"] == "application/octet-stream"
    assert raw.headers["content-disposition"].startswith("attachment")
    assert raw.content[item["evidence"]["raw_start"]:item["evidence"]["raw_end"]].decode() == item["evidence"]["raw_fragment"]

    # подмена файла в хранилище обнаруживается
    with database.read_session() as db:
        rel_path = db.get(Snapshot, snapshot["id"]).rel_path
    path = api.app.state.store.resolve(rel_path)
    path.write_bytes(path.read_bytes().replace(b"Money Stock", b"Money Stuck"))
    tampered = viewer.get(f"/api/items/{item['id']}/verify").json()
    assert tampered["ok"] is False and tampered["snapshot"]["ok"] is False
    assert viewer.get("/api/snapshots/99999/raw").status_code == 404
    assert viewer.get("/api/items/99999/verify").status_code == 404


# ----------------------------------------------------------------------------- реестр источников


def test_source_registry_requires_approval_by_supervisor(api):
    api.seed()
    admin, supervisor, analyst = api.as_("demo.admin"), api.as_("demo.supervisor"), api.as_("demo.analyst")
    institution = next(i for i in admin.get("/api/meta").json()["institutions"] if i["key"] == "jp-boj")
    new_url = "https://www.boj.or.jp/en/rss/speeches.xml"
    body = {"institution_id": institution["id"], "key": "boj-speeches", "name": "Выступления", "url": new_url,
            "language": "en", "doc_type": "speech"}

    assert analyst.post("/api/sources", json=body).status_code == 403
    assert admin.post("/api/sources", json={**body, "url": "ftp://x"}).status_code == 400
    assert admin.post("/api/sources", json={**body, "key": "Bad Key"}).status_code == 400
    assert admin.post("/api/sources", json={**body, "doc_type": "nonsense"}).status_code == 400
    created = admin.post("/api/sources", json=body)
    assert created.status_code == 200 and created.json()["status"] == "proposed"
    sid = created.json()["id"]
    assert admin.post("/api/sources", json=body).status_code == 400  # ключ занят

    api.routes.feed(new_url, [{"title": "Speech by Governor at the conference", "link": "https://www.boj.or.jp/en/s.htm",
                               "pubDate": hours_ago(2)}])
    api.collector.run_once(force=True, pages=False)
    assert new_url not in {str(r.url) for r in api.routes.requests}  # предложенный источник не опрашивается

    assert admin.post(f"/api/sources/{sid}/approve", json={}).status_code == 403   # администратор не утверждает
    assert analyst.post(f"/api/sources/{sid}/approve", json={}).status_code == 403
    approved = supervisor.post(f"/api/sources/{sid}/approve", json={"note": "Согласовано"}).json()
    assert approved["status"] == "approved" and approved["approved_by"].startswith("Руководитель (демо)")
    assert supervisor.post(f"/api/sources/{sid}/approve", json={}).status_code == 400

    api.collector.run_once(pages=False)
    assert new_url in {str(r.url) for r in api.routes.requests}
    row = next(s for s in analyst.get("/api/sources").json()["items"] if s["id"] == sid)
    assert row["health"] == "ok" and row["items_total"] == 1
    fetches = analyst.get(f"/api/sources/{sid}/fetches").json()["items"]
    assert fetches[0]["outcome"] == "ok" and fetches[0]["items_new"] == 1

    # смена адреса возвращает источник на утверждение
    changed = admin.patch(f"/api/sources/{sid}", json={"url": "https://www.boj.or.jp/en/rss/speeches2.xml"}).json()
    assert changed["status"] == "proposed" and changed["approved_by"] is None
    assert admin.patch(f"/api/sources/{sid}", json={"poll_minutes": 2}).status_code == 400
    assert admin.post(f"/api/sources/{sid}/suspend", json={"note": ""}).status_code == 400
    assert admin.post(f"/api/sources/{sid}/suspend", json={"note": "Лента закрыта"}).json()["status"] == "suspended"
    actions = [r["action"] for r in supervisor.get("/api/audit", params={"entity_type": "source"}).json()["items"]]
    assert actions == ["source.suspend", "source.update", "source.approve", "source.propose"]


def test_manual_collection_is_admin_only_and_runs_in_background(api):
    api.routes.feed(BOJ_EN, [{**MONEY, "pubDate": hours_ago(3)}])
    assert api.as_("demo.analyst").post("/api/collect", json={}).status_code == 403
    admin = api.as_("demo.admin")
    assert admin.post("/api/collect", json={}).json() == {"started": True}
    for _ in range(100):
        status = admin.get("/api/collect/status").json()
        if not status["running"] and status["last"]:
            break
        time.sleep(0.05)
    assert status["last"]["items_new"] == 1 and status["last"]["trigger"] == "manual"
    assert admin.get("/api/events").json()["total"] == 1


# ----------------------------------------------------------------------------- подборки и экспорт


def test_collections_and_evidence_export(api):
    api.routes.feed(BOJ_EN, [{"title": "=HYPERLINK(\"http://evil.example\",\"click\")", "link": "https://www.boj.or.jp/en/a.htm",
                              "description": "<script>alert('x')</script>Statement text <b>bold</b>.", "pubDate": hours_ago(2)}])
    api.routes.feed(FRB_ALL, [{**FOMC, "pubDate": hours_ago(5)}, {**APPROVAL, "pubDate": hours_ago(30)}])
    api.collector.run_once(force=True, pages=False)
    analyst, supervisor = api.as_("demo.analyst"), api.as_("demo.supervisor")
    fomc, approval, evil = (event_id(analyst, q) for q in ("FOMC", "Example Bancorp", "HYPERLINK"))

    assert analyst.post("/api/collections", json={"name": "  "}).status_code == 400
    collection = analyst.post("/api/collections", json={"name": "Доклад за неделю", "description": "ДКП"}).json()
    cid = collection["id"]
    assert analyst.post(f"/api/collections/{cid}/events", json={"event_ids": [fomc, evil, 424242]}).json() == {"added": 2}
    assert analyst.post(f"/api/collections/{cid}/events", json={"event_ids": [fomc]}).json() == {"added": 0}
    assert analyst.get("/api/collections").json()["items"][0]["count"] == 2
    assert {c["id"] for c in analyst.get("/api/events", params={"collection": cid}).json()["items"]} == {fomc, evil}
    assert analyst.get(f"/api/events/{fomc}").json()["collections"] == [{"id": cid, "name": "Доклад за неделю"}]

    analyst.post(f"/api/events/{fomc}/review", json={"status": "verified", "comment": "Подтверждено."})
    analyst.post(f"/api/events/{fomc}/followup/escalate", json={"note": "Важно для доклада."})
    supervisor.post(f"/api/events/{fomc}/followup/decision", json={"text": "В доклад включить."})

    # CSV: кодировка и разделитель для Excel, формулы обезврежены
    response = analyst.get("/api/export", params={"format": "csv", "collection": cid})
    assert response.status_code == 200 and response.content.startswith(b"\xef\xbb\xbf")
    assert "attachment" in response.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig")), delimiter=";"))
    header, data = rows[0], rows[1:]
    assert len(data) == 2 and header[0] == "№ карточки"
    by_title = {r[header.index("Заголовок")]: r for r in data}
    assert "'=HYPERLINK(\"http://evil.example\",\"click\")" in by_title
    fomc_row = by_title[FOMC["title"]]
    assert fomc_row[header.index("Статус проверки")] == "Проверено"
    assert fomc_row[header.index("Комментарий аналитика")] == "Подтверждено."
    assert len(fomc_row[header.index("sha256 снимка ленты")]) == 64
    assert "Отметка о рассмотрении" in header and "Решение" not in header
    assert "В доклад включить." not in response.text
    sup_csv = supervisor.get("/api/export", params={"format": "csv", "collection": cid}).content.decode("utf-8-sig")
    assert "В доклад включить." in sup_csv

    # HTML: внешнее содержимое экранировано
    html = analyst.get("/api/export", params={"format": "html", "collection": cid}).text
    assert "<script>" not in html and "alert(" not in html  # скрипт вырезан ещё при нормализации текста
    assert "=HYPERLINK(&quot;http://evil.example&quot;" in html  # заголовок выведен как текст, не как разметка
    assert "Statement text bold." in html and "Подборка (id)" in html

    # JSON и ZIP
    payload = analyst.get("/api/export", params={"format": "json", "ids": f"{fomc},{approval}"}).json()
    assert payload["meta"]["count"] == 2 and payload["meta"]["criteria"] == {"Выбранные карточки": 2}
    assert {c["id"] for c in payload["cards"]} == {fomc, approval} and "decision" not in payload["cards"][0]

    archive = zipfile.ZipFile(io.BytesIO(analyst.get("/api/export", params={"format": "zip", "collection": cid}).content))
    names = set(archive.namelist())
    assert {"README.txt", "report.html", "cards.csv", "cards.json", "manifest.json"} <= names
    manifest = json.loads(archive.read("manifest.json"))
    snapshots = [f for f in manifest["files"] if f["path"].startswith("snapshots/")]
    assert len(snapshots) == 2 and manifest["missing_snapshots"] == []
    for entry in manifest["files"]:
        content = archive.read(entry["path"])
        assert hashlib.sha256(content).hexdigest() == entry["sha256"]
        if entry["path"].startswith("snapshots/"):
            assert entry["sha256"] in entry["path"] and entry["intact"] is True  # имя файла = sha256 содержимого

    assert analyst.get("/api/export", params={"format": "xlsx"}).status_code == 400
    assert analyst.get("/api/export", params={"format": "csv", "q": "no-such-thing"}).status_code == 400
    exports = supervisor.get("/api/audit", params={"action": "export."}).json()["items"]
    assert len(exports) == 5 and all(len(e["payload"]["sha256"]) == 64 for e in exports)

    assert analyst.delete(f"/api/collections/{cid}/events/{evil}").status_code == 200
    assert analyst.delete(f"/api/collections/{cid}/events/{evil}").status_code == 404
    assert analyst.delete(f"/api/collections/{cid}").status_code == 200
    assert analyst.get("/api/collections").json()["items"] == []
    assert supervisor.get("/api/audit/verify").json()["ok"] is True


def test_export_refuses_oversized_selection(api, monkeypatch):
    api.seed()
    from cbmonitor import export

    monkeypatch.setattr(export, "MAX_EVENTS", 2)
    analyst = api.as_("demo.analyst")
    response = analyst.get("/api/export", params={"format": "csv"})
    assert response.status_code == 400 and "слишком велика" in response.json()["detail"]


def test_stored_cards_reference_existing_rows(api):
    api.seed()
    with database.read_session() as db:
        for event in db.scalars(select(Event)):
            assert db.get(Item, event.primary_item_id).event_id == event.id
        assert db.scalar(select(Source).where(Source.key == "frb-all")).status == "approved"
