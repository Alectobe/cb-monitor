"""Сквозные тесты сбора на управляемой «сети» (httpx.MockTransport)."""
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from cbmonitor import db as database
from cbmonitor.evidence import SnapshotStore
from cbmonitor.models import Event, Fetch, Item, ItemRevision, Snapshot, Source
from cbmonitor.timeutil import utcnow

from .conftest import BIS_SPEECHES, BOJ_EN, BOJ_JA, FRB_ALL, FRB_MONETARY, FRB_SPEECHES, hours_ago

FOMC_URL = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm"
FOMC = {"title": "Federal Reserve issues FOMC statement", "link": FOMC_URL, "guid": FOMC_URL}


def one(db, stmt):
    return db.scalars(stmt).one()


def source_by_key(db, key):
    return one(db, select(Source).where(Source.key == key))


def test_ingest_creates_item_event_and_verifiable_evidence(collector, routes, app_db):
    routes.feed(FRB_ALL, [
        {**FOMC, "pubDate": hours_ago(5)},
        {"title": "Federal Reserve Board announces approval of application by Example Bancorp",
         "link": "https://www.federalreserve.gov/newsevents/pressreleases/orders20261109a.htm",
         "description": "The Board approved the application under the Bank Holding Company Act.",
         "pubDate": hours_ago(30)},
    ], etag='"v1"')
    summary = collector.run_once(force=True, pages=False)
    assert summary["items_new"] == 2 and summary["error"] == 0

    store = SnapshotStore(app_db.snapshots_dir)
    with database.read_session() as db:
        items = list(db.scalars(select(Item).order_by(Item.published_at)))
        assert [i.title for i in items][1] == FOMC["title"]
        fomc = items[1]
        # происхождение: снимок существует, хеш сходится, фрагмент совпадает со снимком байт в байт
        snap = fomc.snapshot
        assert store.verify(snap.rel_path, snap.sha256)["ok"]
        raw = store.read(snap.rel_path)
        assert raw[fomc.raw_start:fomc.raw_end].decode("utf-8") == fomc.raw_fragment
        assert "<title>Federal Reserve issues FOMC statement</title>" in fomc.raw_fragment
        assert fomc.link_host_ok and fomc.reliability == "A"
        assert fomc.published_basis == "explicit_tz" and fomc.is_backfill is True
        assert all(c["ok"] for c in fomc.reliability_checks if c["counts"])
        # карточка
        event = db.get(Event, fomc.event_id)
        assert event.title == FOMC["title"] and event.doc_type == "policy_decision"
        assert event.priority == "high" and event.priority_origin == "auto"
        assert event.review_status == "new" and event.item_count == 1
        assert event.country_code == "US" and event.region == "Северная Америка"
        assert "fomc" in event.search_text
        assert {t.code for t in event.topics} >= {"monetary_policy"}
        src = source_by_key(db, "frb-all")
        assert src.etag == '"v1"' and src.items_total == 2 and src.last_outcome == "ok"
        assert src.consecutive_failures == 0 and src.next_due_at > utcnow()


def test_repeat_poll_is_cheap_and_creates_no_duplicates(collector, routes):
    routes.feed(FRB_ALL, [{**FOMC, "pubDate": hours_ago(5)}], etag='"v1"')
    routes.feed(BOJ_EN, [{"title": "Money Stock (Oct.)", "link": "https://www.boj.or.jp/en/statistics/money/ms/ms2610.pdf",
                          "pubDate": hours_ago(3)}])
    collector.run_once(force=True, pages=False)
    second = collector.run_once(force=True, pages=False)
    assert second["items_new"] == 0
    with database.read_session() as db:
        assert db.scalar(select(func.count()).select_from(Item)) == 2
        assert db.scalar(select(func.count()).select_from(Event)) == 2
        frb = [f.outcome for f in db.scalars(select(Fetch).where(Fetch.source_id == source_by_key(db, "frb-all").id).order_by(Fetch.id))]
        boj = [f for f in db.scalars(select(Fetch).where(Fetch.source_id == source_by_key(db, "boj-en").id).order_by(Fetch.id))]
        assert frb == ["ok", "not_modified"]            # ETag → 304
        assert [f.outcome for f in boj] == ["ok", "unchanged"]  # ETag нет → сравнение по sha256
        assert boj[1].snapshot_id is None and boj[1].sha256 == boj[0].sha256
    conditional = [r for r in routes.requests if str(r.url) == FRB_ALL and r.headers.get("if-none-match")]
    assert len(conditional) == 1


def test_same_publication_in_two_feeds_is_one_card(collector, routes):
    routes.feed(FRB_ALL, [{**FOMC, "pubDate": hours_ago(5)}])
    routes.feed(FRB_MONETARY, [{**FOMC, "pubDate": hours_ago(5)}])
    collector.run_once(force=True, pages=False)
    with database.read_session() as db:
        items = list(db.scalars(select(Item)))
        events = list(db.scalars(select(Event)))
        assert len(items) == 2 and len(events) == 1
        assert {i.link_reason for i in items} == {"first", "url"}
        assert events[0].item_count == 2 and events[0].source_count == 2


def test_language_versions_merge_and_preferred_language_leads(collector, routes):
    when = hours_ago(4)
    routes.feed(BOJ_EN, [{"title": "Money Stock (Oct.)", "link": "https://www.boj.or.jp/en/statistics/money/ms/ms2610.pdf",
                          "pubDate": when}])
    routes.feed(BOJ_JA, [{"title": "マネーストック（10月）", "link": "https://www.boj.or.jp/statistics/money/ms/ms2610.pdf",
                          "pubDate": when}], language="ja")
    collector.run_once(force=True, pages=False)
    with database.read_session() as db:
        event = one(db, select(Event))
        assert event.item_count == 2 and event.languages == ["en", "ja"]
        assert event.title == "Money Stock (Oct.)" and event.language == "en"
        assert {i.link_reason for i in event.items} == {"first", "lang_variant"}
        assert "マネーストック" in event.search_text  # поиск находит карточку и по второму языку


EN_RELEASE = ("Risks to financial stability remain elevated | The 2026 Financial Stability Review of the Bank of Japan "
              "sees challenges from high valuations and the rising credit risk")
DE_RELEASE = ("Risiken für die Finanzstabilität bleiben erhöht | Finanzstabilitätsbericht 2026 der Bank of Japan sieht "
              "Herausforderungen durch hohe Bewertungen und die steigenden Kreditrisiken")


def test_translation_published_at_the_same_minute_under_another_address(collector, routes):
    when = hours_ago(4)
    routes.feed(BOJ_EN, [
        {"title": EN_RELEASE, "link": "https://www.boj.or.jp/en/press/risks-to-financial-stability-1014714", "pubDate": when},
        {"title": DE_RELEASE, "link": "https://www.boj.or.jp/de/presse/risiken-fuer-die-finanzstabilitaet-1014712", "pubDate": when},
    ])
    collector.run_once(force=True, pages=False)
    with database.read_session() as db:
        event = one(db, select(Event))
        assert event.languages == ["de", "en"] and event.item_count == 2
        linked = next(i for i in event.items if i.link_reason != "first")
        assert linked.link_reason == "lang_variant" and "одновременно" in linked.link_detail


def test_ambiguous_simultaneous_releases_are_left_apart(collector, routes):
    when = hours_ago(4)
    routes.feed(BOJ_EN, [
        {"title": EN_RELEASE, "link": "https://www.boj.or.jp/en/press/a", "pubDate": when},
        {"title": "Bank of Japan 2026 survey shows that the outlook for payments and cash is stable",
         "link": "https://www.boj.or.jp/en/press/b", "pubDate": when},
        {"title": DE_RELEASE, "link": "https://www.boj.or.jp/de/presse/c", "pubDate": when},
    ])
    collector.run_once(force=True, pages=False)
    with database.read_session() as db:
        # немецкий текст подходит к обоим английским по формальным признакам — склейки нет
        assert db.scalar(select(func.count()).select_from(Event)) == 3


def test_aggregator_copy_joins_the_primary_source_card(collector, routes):
    spoken = hours_ago(30)
    routes.feed(FRB_SPEECHES, [{"title": "Waller, The Case for Cutting Now",
                                "link": "https://www.federalreserve.gov/newsevents/speech/waller20261110a.htm",
                                "description": "At the Economic Club, Washington, D.C.", "pubDate": spoken}])
    routes.feed(BIS_SPEECHES, [{
        "title": "Christopher J Waller: The case for cutting now",
        "link": "https://www.bis.org/review/r261112a.htm",
        "description": ("Speech by Mr Christopher J Waller, Member of the Board of Governors of the Federal Reserve "
                        f"System, at the Economic Club, Washington DC, {spoken.strftime('%d %B %Y')}."),
        "pubDate": hours_ago(2)}])
    collector.run_once(force=True, pages=False)
    with database.read_session() as db:
        event = one(db, select(Event))
        assert event.item_count == 2
        # основным остаётся первоисточник: класс надёжности A, институт — ФРС
        assert event.reliability == "A" and event.institution.key == "us-frb"
        assert event.url.startswith("https://www.federalreserve.gov/")
        assert {i.link_reason for i in event.items} == {"first", "aggregator"}
        bis_item = next(i for i in event.items if i.source.origin == "aggregator")
        assert bis_item.reliability == "B"


def test_unrelated_aggregator_item_stays_separate(collector, routes):
    routes.feed(FRB_SPEECHES, [{"title": "Waller, The Case for Cutting Now",
                                "link": "https://www.federalreserve.gov/newsevents/speech/waller20261110a.htm",
                                "pubDate": hours_ago(30)}])
    routes.feed(BIS_SPEECHES, [{"title": "Harvesh Seegolam: Launch of the digital rupee pilot",
                                "link": "https://www.bis.org/review/r261112b.htm",
                                "description": "Speech by the Governor of the Bank of Mauritius, Port Louis, 3 November 2026.",
                                "pubDate": hours_ago(2)}])
    collector.run_once(force=True, pages=False)
    with database.read_session() as db:
        assert db.scalar(select(func.count()).select_from(Event)) == 2


def test_items_older_than_window_are_skipped(collector, routes):
    routes.feed(FRB_ALL, [{**FOMC, "pubDate": utcnow() - timedelta(days=90)},
                          {"title": "Fresh release on payment systems", "link": "https://www.federalreserve.gov/x.htm",
                           "pubDate": hours_ago(1)}])
    collector.run_once(force=True, pages=False)
    with database.read_session() as db:
        assert [i.title for i in db.scalars(select(Item))] == ["Fresh release on payment systems"]
        fetch = one(db, select(Fetch).where(Fetch.source_id == source_by_key(db, "frb-all").id))
        assert fetch.items_seen == 2 and fetch.items_new == 1 and fetch.items_skipped_old == 1


def test_source_edit_is_recorded_as_revision(collector, routes):
    item = {"title": "Statement on liquidity facility", "link": "https://www.federalreserve.gov/s.htm",
            "guid": "frb-statement-1", "description": "The facility will run until March.", "pubDate": hours_ago(6)}
    routes.feed(FRB_ALL, [item])
    collector.run_once(force=True, pages=False)
    with database.write_session() as db:  # аналитик успел проверить карточку
        event = one(db, select(Event))
        event.review_status, event.reviewed_at, event.reviewed_by = "verified", utcnow(), "Аналитик"

    routes.feed(FRB_ALL, [{**item, "description": "The facility will run until June."}])
    summary = collector.run_once(force=True, pages=False)
    assert summary["items_new"] == 0 and summary["items_updated"] == 1
    with database.read_session() as db:
        stored = one(db, select(Item))
        revision = one(db, select(ItemRevision))
        assert stored.summary.endswith("until June.") and stored.revision_count == 1
        assert revision.summary.endswith("until March.") and revision.snapshot_id == stored.snapshot_id
        assert stored.version_snapshot_id != stored.snapshot_id  # новая версия — в новом снимке
        assert "until June." in stored.raw_fragment and "until March." in revision.raw_fragment
        event = one(db, select(Event))
        assert event.review_status == "verified" and event.changed_after_review is True
        assert db.scalar(select(func.count()).select_from(Snapshot).where(Snapshot.kind == "feed")) >= 2


def test_failures_are_logged_and_backed_off(collector, routes, app_db):
    routes.raw(FRB_ALL, 500)
    routes.raw(FRB_MONETARY, 403)
    routes.raw(FRB_SPEECHES, 200, b"<html><body>Maintenance</body></html>", {"content-type": "text/html"})
    summary = collector.run_once(force=True, pages=False)
    assert summary["error"] == 2 and summary["blocked"] == 1
    assert {e["source"] for e in summary["errors"]} == {"frb-all", "frb-monetary", "frb-speeches"}
    with database.read_session() as db:
        all_src, monetary, speeches = (source_by_key(db, k) for k in ("frb-all", "frb-monetary", "frb-speeches"))
        assert all_src.last_outcome == "error" and all_src.last_http_status == 500
        assert monetary.last_outcome == "blocked" and "403" in monetary.last_error
        assert speeches.last_outcome == "error" and "не является лентой" in speeches.last_error
        assert all_src.consecutive_failures == 1 and all_src.last_success_at is None
    collector.run_once(force=True, pages=False)
    with database.read_session() as db:
        src = source_by_key(db, "frb-all")
        assert src.consecutive_failures == 2
        # интервал опроса вырос: 30 мин × 2² = 2 часа
        assert src.next_due_at - src.last_fetch_at >= timedelta(minutes=app_db.default_poll_minutes * 4 - 1)


def test_only_due_and_approved_sources_are_polled(collector, routes):
    routes.feed(FRB_ALL, [{**FOMC, "pubDate": hours_ago(5)}])
    with database.write_session() as db:
        source_by_key(db, "frb-monetary").status = "suspended"
        source_by_key(db, "boj-ja").status = "proposed"
    first = collector.run_once(pages=False)       # срок пришёл всем утверждённым
    assert first["sources"] == 4
    assert collector.run_once(pages=False)["sources"] == 0  # повторно — никому
    polled = {str(r.url) for r in routes.requests}
    assert FRB_MONETARY not in polled and BOJ_JA not in polled


def test_date_without_timezone_uses_institution_zone(collector, routes):
    moment = hours_ago(5).replace(microsecond=0)
    naive = moment.astimezone(ZoneInfo("Asia/Tokyo")).strftime("%a, %d %b %Y %H:%M:%S")
    routes.feed(BOJ_EN, [{"title": "Statement on Monetary Policy", "link": "https://www.boj.or.jp/en/mopo/k.pdf", "pubDate": naive}])
    collector.run_once(force=True, pages=False)
    with database.read_session() as db:
        item = one(db, select(Item))
        assert item.published_basis == "assumed_tz:Asia/Tokyo"
        assert abs((item.published_at - moment).total_seconds()) < 1 or item.published_precision == "date"


def test_missing_date_falls_back_to_url_then_to_receipt_time(collector, routes):
    routes.feed(FRB_ALL, [
        {"title": "Powell, Semiannual Monetary Policy Report to the Congress",
         "link": f"https://www.federalreserve.gov/newsevents/testimony/powell{hours_ago(48):%Y%m%d}a.htm",
         "pubDate": "Sat, 30 Dec 1899 15:00:00 GMT"},
        {"title": "Notice without any date", "link": "https://www.federalreserve.gov/notice.htm"},
    ])
    collector.run_once(force=True, pages=False)
    with database.read_session() as db:
        by_title = {i.title: i for i in db.scalars(select(Item))}
        inferred = by_title["Powell, Semiannual Monetary Policy Report to the Congress"]
        assert inferred.published_basis == "inferred_from_url" and inferred.published_precision == "date"
        undated = by_title["Notice without any date"]
        assert undated.published_at is None and undated.published_basis == "missing"
        event = db.get(Event, undated.event_id)
        assert event.event_time == undated.first_seen_at and event.published_precision == "none"
        for item in (inferred, undated):
            date_check = next(c for c in item.reliability_checks if c["code"] == "date")
            assert date_check["ok"] is False
            assert db.get(Event, item.event_id).reliability_flags >= 1


# ----------------------------------------------------------------------------- копии первоисточников

PAGE_URL = "https://www.boj.or.jp/en/mopo/mpmdeci/state_2026/k261030a.htm"
PAGE_HTML = """<html><head><title>BoJ</title><script>var x = 'monetary';</script></head><body>
<nav><a href="/">Home</a> <a href="/en/">English</a> Statistics Research</nav>
<main><h1>Statement on Monetary Policy</h1>
<p>At the Monetary Policy Meeting held today, the Policy Board of the Bank of Japan decided, by a majority vote,
to set the following guideline for money market operations for the intermeeting period.</p>
<p>The Bank will encourage the uncollateralized overnight call rate to remain at around 1.0 percent. Japan's economy
has recovered moderately, although some weakness has been seen in part. Inflation expectations have risen moderately.</p>
</main><footer>Copyright Bank of Japan. All rights reserved. Contact us for further information.</footer></body></html>"""


def _boj_item(link=PAGE_URL):
    return {"title": "Statement on Monetary Policy", "link": link, "pubDate": hours_ago(3)}


def test_page_copy_is_stored_and_supplies_excerpt(collector, routes, app_db):
    routes.feed(BOJ_EN, [_boj_item()])
    routes.page(PAGE_URL, PAGE_HTML)
    summary = collector.run_once(force=True)
    assert summary["pages_captured"] == 1
    with database.read_session() as db:
        item = one(db, select(Item))
        assert item.page_status == "captured" and item.excerpt_origin == "page"
        assert item.excerpt.startswith("At the Monetary Policy Meeting held today")
        assert "Home" not in item.excerpt and "Copyright" not in item.excerpt and "var x" not in item.excerpt
        page = item.page_snapshot
        assert page.kind == "page" and page.rel_path.endswith(".html")
        assert SnapshotStore(app_db.snapshots_dir).read(page.rel_path) == PAGE_HTML.encode("utf-8")
        event = db.get(Event, item.event_id)
        assert event.excerpt == item.excerpt
        # текст страницы улучшил классификацию: основание указывает на позиции во фрагменте
        topic = next(t for t in event.topics if t.code == "monetary_policy")
        assert any(m["field"] == "text" for m in topic.basis["matches"])
    assert collector.capture_pages() == 0  # очередь пуста, повторно страница не запрашивается


def test_robots_txt_is_respected(collector, routes):
    routes.feed(BOJ_EN, [_boj_item()])
    routes.page(PAGE_URL, PAGE_HTML)
    routes.raw("https://www.boj.or.jp/robots.txt", 200, b"User-agent: *\nDisallow: /en/mopo/\n", {"content-type": "text/plain"})
    assert collector.run_once(force=True)["pages_captured"] == 0
    with database.read_session() as db:
        item = one(db, select(Item))
        assert item.page_status == "robots" and item.page_snapshot_id is None
    assert PAGE_URL not in {str(r.url) for r in routes.requests}


def test_pdf_is_stored_without_text_extraction(collector, routes):
    url = "https://www.boj.or.jp/en/statistics/money/ms/ms2610.pdf"
    routes.feed(BOJ_EN, [{"title": "Money Stock (Oct.)", "link": url, "pubDate": hours_ago(3)}])
    routes.raw(url, 200, b"%PDF-1.7 binary", {"content-type": "application/pdf"})
    assert collector.run_once(force=True)["pages_captured"] == 1
    with database.read_session() as db:
        item = one(db, select(Item))
        assert item.page_status == "binary" and item.excerpt == "" and item.page_snapshot.rel_path.endswith(".pdf")


def test_links_outside_official_domains_are_flagged_and_not_fetched(collector, routes):
    routes.feed(FRB_ALL, [{"title": "Joint statement with partner agencies", "link": "https://partner.example.com/joint.htm",
                           "pubDate": hours_ago(2)}])
    collector.run_once(force=True)
    with database.read_session() as db:
        item = one(db, select(Item))
        assert item.link_host_ok is False and item.page_status == "foreign_host"
        check = next(c for c in item.reliability_checks if c["code"] == "link_domain")
        assert check["ok"] is False and "partner.example.com" in check["text"]
        assert db.get(Event, item.event_id).reliability_flags == 1
    assert "https://partner.example.com/joint.htm" not in {str(r.url) for r in routes.requests}


def test_page_fetch_failure_is_recorded(collector, routes):
    routes.feed(BOJ_EN, [_boj_item()])
    routes.raw(PAGE_URL, 503)
    assert collector.run_once(force=True)["pages_captured"] == 0
    with database.read_session() as db:
        item = one(db, select(Item))
        assert item.page_status == "failed" and "503" in item.page_error
