"""Источники без RSS: сквозной сбор со страницы со списком, robots.txt, смена вёрстки, API, реестр, миграция."""
import csv
import io
import textwrap

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, inspect, select, text

from cbmonitor import db as database
from cbmonitor.api import create_app
from cbmonitor.evidence import SnapshotStore
from cbmonitor.ingest import reextract_page_texts
from cbmonitor.models import Event, Fetch, Institution, Item, Source
from cbmonitor.registry import RegistryError, load_registry, sync_registry
from cbmonitor.timeutil import utcnow
from cbmonitor.views import source_health

from .conftest import ALL_FEEDS, hours_ago

LISTING = "https://www.boj.or.jp/en/announcements/index.htm"
RULES = {"item": "div.posts__item", "link": "h3.posts__title a", "date": "time", "date_attr": "datetime"}
HDR = {"x-cbm-request": "1"}


def listing(*items, charset="utf-8") -> str:
    """Страница со списком в разметке, повторяющей сайт нацбанка Казахстана."""
    rows = "".join(textwrap.dedent(f"""
        <div class="posts__item"><div class="posts__inner"><div class="posts__info">
          <h3 class="posts__title"> <a href="{href}" >{title}</a> </h3>
          <div class="posts__meta"><div class="posts__date"> <time datetime="{when:%Y-%m-%d}">{when:%d.%m.%Y}</time> </div></div>
        </div></div></div>""") for title, href, when in items)
    return (f'<!doctype html><html lang="en"><head><meta charset="{charset}"><title>Announcements</title></head><body>'
            '<nav class="menu"><a href="/en/about/">About the Bank and its organisation</a></nav>'
            f'<div class="posts">{rows}</div></body></html>')


DECISION = ("Policy rate lowered to 0.75 percent", "/en/announcements/release_2026/rel261110a.htm")
REPORT = ("Financial System Report published", "/en/announcements/release_2026/rel261105b.htm")


@pytest.fixture()
def html_source(app_db):
    with database.write_session() as db:
        inst = db.scalars(select(Institution).where(Institution.key == "jp-boj")).one()
        source = Source(key="boj-html", institution_id=inst.id, name="Объявления (страница)", url=LISTING, kind="html",
                        parser_config=dict(RULES), language="en", doc_type_default="press_release", status="approved",
                        approved_by="тест", approved_at=utcnow(), topic_hints={})
        db.add(source)
        db.flush()
        return source.id


def the_source(db):
    return db.scalars(select(Source).where(Source.key == "boj-html")).one()


# ----------------------------------------------------------------------------- сбор


def test_listing_page_is_collected_like_a_feed(collector, routes, html_source, app_db):
    routes.page(LISTING, listing((*DECISION, hours_ago(20)), (*REPORT, hours_ago(140))))
    summary = collector.run_once(force=True, pages=False)
    assert summary["items_new"] == 2 and summary["error"] == 0 and summary["blocked"] == 0

    store = SnapshotStore(app_db.snapshots_dir)
    with database.read_session() as db:
        items = {i.title: i for i in db.scalars(select(Item))}
        decision = items[DECISION[0]]
        assert decision.url == "https://www.boj.or.jp" + DECISION[1] and decision.link_host_ok
        assert decision.published_precision == "date" and decision.published_local == f"{hours_ago(20):%Y-%m-%d}"
        assert decision.published_basis == "assumed_tz:Asia/Tokyo" and decision.guid == "boj.or.jp" + DECISION[1]
        # доказательства: снимок страницы сохранён как .html, запись совпадает с ним байт в байт
        snapshot = decision.snapshot
        assert snapshot.rel_path.endswith(".html") and store.verify(snapshot.rel_path, snapshot.sha256)["ok"]
        raw = store.read(snapshot.rel_path)
        assert raw[decision.raw_start:decision.raw_end].decode("utf-8") == decision.raw_fragment
        assert decision.raw_fragment.startswith('<div class="posts__item">') and REPORT[0] not in decision.raw_fragment
        assert all(c["ok"] for c in decision.reliability_checks if c["counts"])
        # дальше — общий конвейер: классификация и карточка
        event = db.get(Event, decision.event_id)
        assert event.doc_type == "policy_decision" and event.priority == "high"
        assert db.get(Event, items[REPORT[0]].event_id).doc_type == "report"
        assert the_source(db).last_outcome == "ok" and decision.page_status == "pending"

    # тот же ответ — без повторной обработки; новая запись на странице — только она и добавляется
    assert collector.run_once(force=True, pages=False)["items_new"] == 0
    routes.page(LISTING, listing(("Statement on Monetary Policy", "/en/announcements/release_2026/k261112a.htm", hours_ago(1)),
                                 (*DECISION, hours_ago(20)), (*REPORT, hours_ago(140))))
    assert collector.run_once(force=True, pages=False)["items_new"] == 1
    with database.read_session() as db:
        outcomes = [f.outcome for f in db.scalars(select(Fetch).where(Fetch.source_id == html_source).order_by(Fetch.id))]
        assert outcomes == ["ok", "unchanged", "ok"]
        assert db.scalar(select(func.count()).select_from(Item)) == 3


def test_robots_txt_prohibition_is_respected_for_listing_pages(collector, routes, html_source):
    routes.page(LISTING, listing((*DECISION, hours_ago(20))))
    routes.raw("https://www.boj.or.jp/robots.txt", 200, b"User-agent: Baiduspider\nAllow: /\nUser-agent: *\nDisallow: /\n",
               {"content-type": "text/plain"})
    summary = collector.run_once(force=True, pages=False)
    assert summary["blocked"] == 1 and summary["items_new"] == 0
    assert LISTING not in {str(r.url) for r in routes.requests}  # страница даже не запрашивалась
    with database.read_session() as db:
        source = the_source(db)
        assert source.last_outcome == "blocked" and "robots.txt" in source.last_error
        assert source_health(source, utcnow())[0] == "blocked"
        assert db.scalar(select(func.count()).select_from(Item)) == 0


def test_layout_change_surfaces_as_source_failure(collector, routes, html_source):
    routes.page(LISTING, listing((*DECISION, hours_ago(20))))
    collector.run_once(force=True, pages=False)
    routes.page(LISTING, "<html><body><main><article class='card'><a href='/x'>Policy rate lowered again this month</a></article></main></body></html>")
    summary = collector.run_once(force=True, pages=False)
    assert summary["error"] == 1 and summary["items_new"] == 0
    with database.read_session() as db:
        source = the_source(db)
        assert source.last_outcome == "error" and "div.posts__item" in source.last_error and "вёрстка" in source.last_error
        assert source.consecutive_failures == 1 and source_health(source, utcnow())[0] == "unstable"
        assert db.scalar(select(func.count()).select_from(Item)) == 1  # собранное ранее на месте


def test_broken_rules_are_reported_not_crashed(collector, routes, html_source):
    routes.page(LISTING, listing((*DECISION, hours_ago(20))))
    with database.write_session() as db:
        the_source(db).parser_config = {"item": "div >"}
    assert collector.run_once(force=True, pages=False)["error"] == 1
    with database.read_session() as db:
        assert "Некорректные правила разбора" in the_source(db).last_error


def test_article_copies_are_captured_for_listing_items(collector, routes, html_source):
    routes.page(LISTING, listing((*DECISION, hours_ago(20))))
    article = ("<html><body><main><h1>Policy rate lowered</h1><p>The Policy Board decided to lower the policy interest rate "
               "to 0.75 percent in order to support economic activity while inflation expectations remain anchored. "
               "The decision was taken by a majority vote at the Monetary Policy Meeting held today.</p></main></body></html>")
    routes.page("https://www.boj.or.jp" + DECISION[1], article)
    assert collector.run_once(force=True)["pages_captured"] == 1
    with database.read_session() as db:
        item = db.scalars(select(Item)).one()
        assert item.page_status == "captured" and item.excerpt_origin == "page" and "majority vote" in item.excerpt


def test_page_text_rule_and_reextraction_from_saved_copies(collector, routes, html_source, app_db):
    routes.page(LISTING, listing((*DECISION, hours_ago(20))))
    article = ("<html><head><title>Policy rate lowered | Bank</title></head><body>"
               "<div class='about'>The mission of the Bank is to achieve price stability and to contribute to the stability "
               "of the financial system.</div>"
               "<div class='release'><p>The Policy Board decided to lower the policy interest rate to 0.75 percent in order to "
               "support economic activity while inflation expectations remain anchored. The decision was taken by a majority "
               "vote at the Monetary Policy Meeting held today.</p></div></body></html>")
    routes.page("https://www.boj.or.jp" + DECISION[1], article)
    assert collector.run_once(force=True)["pages_captured"] == 1
    with database.read_session() as db:
        item = db.scalars(select(Item)).one()
        assert item.excerpt.startswith("The mission of the Bank")  # без правила в фрагмент попал служебный абзац

    store = SnapshotStore(app_db.snapshots_dir)
    requests_before = len(routes.requests)
    with database.write_session() as db:
        the_source(db).parser_config = {**RULES, "page_text": "div.release"}
        assert reextract_page_texts(db, store) == {"pages": 1, "pages_changed": 1, "pages_missing": 0}
        assert reextract_page_texts(db, store)["pages_changed"] == 0  # повторный проход ничего не меняет
        item = db.scalars(select(Item)).one()
        assert item.excerpt.startswith("The Policy Board decided") and "mission" not in item.excerpt
        assert item.excerpt_origin == "page"

        # в указанном блоке нет содержательного текста — посторонний текст вместо него не подставляется
        the_source(db).parser_config = {**RULES, "page_text": "div.about"}
        assert reextract_page_texts(db, store)["pages_changed"] == 1
        assert (item.excerpt, item.excerpt_origin) == ("", "none")
    assert len(routes.requests) == requests_before  # фрагмент выводится из сохранённой копии, сайт не запрашивается

    # новая копия снимается уже по правилу источника
    with database.write_session() as db:
        the_source(db).parser_config = {**RULES, "page_text": "div.release"}
        item = db.scalars(select(Item)).one()
        item.page_status, item.page_snapshot_id = "pending", None
    assert collector.capture_pages() == 1
    with database.read_session() as db:
        item = db.scalars(select(Item)).one()
        assert item.excerpt.startswith("The Policy Board decided") and item.excerpt_origin == "page"


HOME = "https://www.boj.or.jp/en/index.htm"
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]


def news_block(*items) -> str:
    """Блок новостей в разметке главной страницы нацбанка Киргизии: дата без года, вместо заголовка — начало текста."""
    rows = "".join(textwrap.dedent(f"""
        <div class="col-md-3 news-element"><div class="news-date"> <div class="news-date">{when.day}-{MONTHS[when.month - 1]}</div> </div>
          <div class="news-content"><div class="news-text"> {text} </div>
          <div class="news-link"> <a href="#"><a href="{href}" >Read more...</a></a> </div></div></div>""")
                   for text, href, when in items)
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Home</title></head><body>'
            f'<div class="block__news"><div class="row news-list">{rows}</div></div></body></html>')


def test_day_and_month_dates_and_teaser_titles_from_a_home_page_block(collector, routes, app_db):
    with database.write_session() as db:
        inst = db.scalars(select(Institution).where(Institution.key == "jp-boj")).one()
        db.add(Source(key="boj-home", institution_id=inst.id, name="Главные новости", url=HOME, kind="html",
                      parser_config={"item": "div.news-element", "title": "div.news-text", "date": "div.news-date",
                                     "date_without_year": True, "link": "a[href*='newsout.jsp']",
                                     "link_pattern": "[?&]item=31(&|$)"},
                      language="en", doc_type_default="press_release", status="approved", approved_by="тест",
                      approved_at=utcnow(), topic_hints={}))
    when = hours_ago(20)
    teaser = "For violation of the requirements of the legislation and regulatory legal acts of the National..."
    routes.page(HOME, news_block((teaser, "newsout.jsp?item=31&lang=ENG&material=135045", when),
                                 (teaser, "newsout.jsp?item=31&lang=ENG&material=135018", when),
                                 ("According to the results of the auction of notes held today...",
                                  "newsout.jsp?item=30&lang=ENG&material=135043", when)))
    summary = collector.run_once(force=True, pages=False)
    assert summary["items_new"] == 2 and summary["error"] == 0  # блок с аукционами (item=30) правилами не берётся

    with database.read_session() as db:
        items = list(db.scalars(select(Item).order_by(Item.id)))
        assert {i.url for i in items} == {"https://www.boj.or.jp/en/newsout.jsp?item=31&lang=ENG&material=135045",
                                          "https://www.boj.or.jp/en/newsout.jsp?item=31&lang=ENG&material=135018"}
        # год в списке не указан: дата восстановлена по дате получения, и это записано как вывод, а не как факт
        assert {i.published_local for i in items} == {f"{when:%Y-%m-%d}"}
        assert {(i.published_basis, i.published_precision) for i in items} == {("inferred_year", "date")}
        assert items[0].published_raw == f"{when.day}-{MONTHS[when.month - 1]}"
        checks = {c["code"]: c for c in items[0].reliability_checks}
        assert checks["date"]["ok"] and "год определён по дате получения" in checks["date"]["text"]
        assert checks["transport"]["text"].startswith("Страница со списком")
        assert "Элемент списка" in checks["raw_fragment"]["text"]
        # одинаковое обрезанное начало текста — не основание считать два сообщения одним
        assert items[0].title == teaser and items[0].event_id != items[1].event_id
        assert db.scalar(select(func.count()).select_from(Event)) == 2
        fetch = db.scalars(select(Fetch).where(Fetch.outcome == "ok").order_by(Fetch.id.desc())).first()
        assert fetch.items_seen == 2 and fetch.parse_warning is None


# ----------------------------------------------------------------------------- API


@pytest.fixture()
def api(settings, routes):
    for url in ALL_FEEDS:
        routes.feed(url, [])
    app = create_app(settings, scheduler=False, transport=httpx.MockTransport(routes))
    with TestClient(app, headers=HDR):
        def as_(username):
            client = TestClient(app, headers=HDR)
            assert client.post("/api/auth/demo-login", json={"username": username}).status_code == 200
            return client

        yield app, as_


def test_admin_proposes_html_source_previews_and_supervisor_approves(api, routes):
    app, as_ = api
    admin, supervisor, analyst = as_("demo.admin"), as_("demo.supervisor"), as_("demo.analyst")
    boj = next(i for i in admin.get("/api/meta").json()["institutions"] if i["key"] == "jp-boj")
    body = {"institution_id": boj["id"], "key": "boj-html", "name": "Объявления (страница)", "url": LISTING, "kind": "html",
            "language": "en"}
    missing = admin.post("/api/sources", json=body)
    assert missing.status_code == 400 and "item" in missing.json()["detail"]
    assert admin.post("/api/sources", json={**body, "parser_config": {"item": "div >"}}).status_code == 400
    assert admin.post("/api/sources", json={**body, "kind": "json", "parser_config": RULES}).status_code == 400
    created = admin.post("/api/sources", json={**body, "parser_config": {"item": "div.news-card"}}).json()
    assert created["kind"] == "html" and created["status"] == "proposed" and created["parser_config"] == {"item": "div.news-card"}
    sid = created["id"]

    # пробный разбор: правила не подошли — приходят подсказки; в базу ничего не пишется
    routes.page(LISTING, listing((*DECISION, hours_ago(20)), (*REPORT, hours_ago(140)),
                                 ("Money Stock statistics for October released", "/en/statistics/ms2610.htm", hours_ago(200))))
    assert analyst.post(f"/api/sources/{sid}/preview").status_code == 403
    assert admin.post("/api/sources/99999/preview").status_code == 404
    failed = admin.post(f"/api/sources/{sid}/preview").json()
    assert failed["ok"] is False and "div.news-card" in failed["error"] and failed["entries"] == []
    assert failed["suggestions"][0]["count"] == 3 and failed["suggestions"][0]["has_dates"] is True
    suggested = failed["suggestions"][0]["item"]

    fixed = admin.patch(f"/api/sources/{sid}", json={"parser_config": {**RULES, "item": suggested}}).json()
    assert fixed["status"] == "proposed" and fixed["parser_config"]["item"] == suggested
    preview = supervisor.post(f"/api/sources/{sid}/preview").json()
    assert preview["ok"] is True and preview["count"] == 3 and preview["suggestions"] == []
    first = preview["entries"][0]
    assert first["title"] == DECISION[0] and first["url"] == "https://www.boj.or.jp" + DECISION[1]
    assert first["host_ok"] is True and first["published_local"] == f"{hours_ago(20):%Y-%m-%d}"
    assert first["published_basis"] == "assumed_tz:Asia/Tokyo"
    with database.read_session() as db:
        assert db.scalar(select(func.count()).select_from(Item)) == 0
        assert db.scalar(select(func.count()).select_from(Fetch).where(Fetch.source_id == sid)) == 0

    # утверждение → сбор → проверка целостности записи по снимку страницы
    assert supervisor.post(f"/api/sources/{sid}/approve", json={}).json()["status"] == "approved"
    app.state.collector.run_once(pages=False)
    card = analyst.get("/api/events", params={"q": "policy rate lowered"}).json()["items"][0]
    item = analyst.get(f"/api/events/{card['id']}").json()["items"][0]
    assert item["source"]["key"] == "boj-html" and item["evidence"]["snapshot"]["file"].endswith(".html")
    assert item["source"]["kind"] == "html"  # по виду источника карточка называет фрагмент страницей, а не лентой
    check = analyst.get(f"/api/items/{item['id']}/verify").json()
    assert check["ok"] is True and check["fragment"]["ok"] is True

    # переключение обратно на ленту убирает правила; смена правил не требует повторного утверждения
    tuned = admin.patch(f"/api/sources/{sid}", json={"parser_config": {**RULES, "limit": 20}}).json()
    assert tuned["status"] == "approved" and tuned["parser_config"]["limit"] == 20
    as_rss = admin.patch(f"/api/sources/{sid}", json={"kind": "rss"}).json()
    assert as_rss["kind"] == "rss" and as_rss["parser_config"] is None
    assert admin.patch(f"/api/sources/{sid}", json={"kind": "html"}).status_code == 400  # без правил нельзя


def test_preview_reports_robots_prohibition(api, routes):
    app, as_ = api
    admin = as_("demo.admin")
    boj = next(i for i in admin.get("/api/meta").json()["institutions"] if i["key"] == "jp-boj")
    sid = admin.post("/api/sources", json={"institution_id": boj["id"], "key": "boj-html", "name": "Страница", "url": LISTING,
                                           "kind": "html", "parser_config": RULES}).json()["id"]
    routes.raw("https://www.boj.or.jp/robots.txt", 200, b"User-agent: *\nDisallow: /\n", {"content-type": "text/plain"})
    result = admin.post(f"/api/sources/{sid}/preview").json()
    assert result["ok"] is False and result["outcome"] == "blocked" and "robots.txt" in result["error"]
    assert LISTING not in {str(r.url) for r in routes.requests}


def test_inferred_year_is_stated_in_the_card_and_in_exports(api, routes):
    app, as_ = api
    analyst = as_("demo.analyst")
    with database.write_session() as db:
        inst = db.scalars(select(Institution).where(Institution.key == "jp-boj")).one()
        db.add(Source(key="boj-home", institution_id=inst.id, name="Главные новости", url=HOME, kind="html",
                      parser_config={"item": "div.news-element", "title": "div.news-text", "date": "div.news-date",
                                     "date_without_year": True, "link": "a[href*='newsout.jsp']"},
                      language="en", doc_type_default="press_release", status="approved", approved_by="тест",
                      approved_at=utcnow(), topic_hints={}))
    when = hours_ago(20)
    routes.page(HOME, news_block(("The Bank publishes its assessment of payment system oversight",
                                  "newsout.jsp?item=31&material=7", when)))
    app.state.collector.run_once(force=True, pages=False)

    card = analyst.get("/api/events", params={"q": "payment system oversight"}).json()["items"][0]
    assert card["published_basis"] == "inferred_year" and card["published_precision"] == "date"
    assert card["published_local"] == f"{when:%Y-%m-%d}"
    detail = analyst.get(f"/api/events/{card['id']}").json()
    assert detail["published_basis"] == "inferred_year" and detail["items"][0]["published_raw"] == f"{when.day}-{MONTHS[when.month - 1]}"

    ids = {"ids": str(card["id"])}
    assert "год определён по дате получения" in analyst.get("/api/export", params={"format": "html", **ids}).text
    rows = list(csv.reader(io.StringIO(analyst.get("/api/export", params={"format": "csv", **ids}).content.decode("utf-8-sig")),
                           delimiter=";"))
    assert rows[1][rows[0].index("Точность даты")] == "date; год определён по дате получения"
    assert analyst.get("/api/export", params={"format": "json", **ids}).json()["cards"][0]["published_basis"] == "inferred_year"


# ----------------------------------------------------------------------------- реестр и схема

REGISTRY = """
version: "t"
countries:
  "CN": {name: Китай, region: Азия и Океания}
institutions:
  - key: cn-pboc
    name: People's Bank of China
    name_ru: Народный банк Китая
    short: НБК
    country: "CN"
    domains: [pbc.gov.cn]
    sources:
      - key: cn-pboc-news
        name: Новости
        url: "https://www.pbc.gov.cn/en/3688110/3688172/index.html"
        kind: html
        html: %s
        status: proposed
        status_note: "robots.txt запрещает автоматический доступ"
"""


def test_registry_accepts_html_sources_and_keeps_proposed_status(app_db, tmp_path):
    path = tmp_path / "sources.yaml"
    path.write_text(REGISTRY % '{item: "td.list a", date_format: "%Y-%m-%d"}', encoding="utf-8")
    with database.write_session() as db:
        sync_registry(db, load_registry(path))
    with database.read_session() as db:
        source = db.scalars(select(Source).where(Source.key == "cn-pboc-news")).one()
        assert source.kind == "html" and source.parser_config == {"item": "td.list a", "date_format": "%Y-%m-%d"}
        assert source.status == "proposed" and source.approved_by is None and "robots.txt" in source.status_note

    for broken, message in (('{link: "a"}', "item"), ('{item: "td >"}', "поле item"), ('{item: "a", junk: 1}', "неизвестные поля")):
        path.write_text(REGISTRY % broken, encoding="utf-8")
        with pytest.raises(RegistryError) as error:
            load_registry(path)
        assert message in str(error.value)
    path.write_text((REGISTRY % '{item: "a"}').replace("kind: html", "kind: rss"), encoding="utf-8")
    with pytest.raises(RegistryError):
        load_registry(path)  # правила html у обычной ленты — ошибка описания


def test_existing_database_gets_new_column_without_losing_data(app_db):
    engine = database.get_engine()
    with engine.begin() as conn:
        before = conn.execute(text("select count(*) from sources")).scalar()
        conn.execute(text("ALTER TABLE sources DROP COLUMN parser_config"))  # база от прежней версии
    assert "parser_config" not in {c["name"] for c in inspect(engine).get_columns("sources")}

    database.configure(app_db)
    engine = database.get_engine()
    assert "parser_config" in {c["name"] for c in inspect(engine).get_columns("sources")}
    with database.read_session() as db:
        sources = list(db.scalars(select(Source)))
        assert len(sources) == before and all(s.parser_config is None and s.kind == "rss" for s in sources)
