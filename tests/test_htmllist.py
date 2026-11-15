from datetime import date

import pytest

from cbmonitor.htmllist import (
    SelectorError,
    compile_selector,
    parse_html,
    parse_listing,
    select,
    select_one,
    suggest_listings,
    validate_config,
)
from cbmonitor.timeutil import find_date, find_day_month

# Разметка повторяет реальные страницы: нацбанк Казахстана, Банк Индонезии, ЦБ Армении, нацбанк Киргизии.
NBK = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Press releases | National Bank</title></head><body>
<nav class="mobile-menu"><ul>
  <li class="mobile-menu__item"><a class="mobile-menu__link" href="/en/page/policy_framework">Framework and purpose of monetary policy</a></li>
  <li class="mobile-menu__item"><a class="mobile-menu__link" href="/en/news/strategy">Monetary Policy Strategy until 2030 and beyond</a></li>
  <li class="mobile-menu__item"><a class="mobile-menu__link" href="/en/news/schedule">Decision making schedule for the base rate</a></li>
</ul></nav>
<div class="posts">
  <div class="posts__item"><div class="posts__inner"><div class="posts__info mt-0 w-100">
    <h3 class="posts__title"> <a href="/en/news/press-relizy/20503" >Base rate lowered to 15.75%</a> </h3>
    <div class="posts__desc"><p><span>Base rate</span></p></div>
    <div class="posts__meta"><div class="posts__date"> <time datetime="2026-10-23">23.10.2026</time> </div></div>
  </div></div></div>
  <div class="posts__item"><div class="posts__inner"><div class="posts__info mt-0 w-100">
    <h3 class="posts__title"> <a href="/en/news/press-relizy/20266" >The base rate was lowered to 16.25% following the forecast round</a> </h3>
    <div class="posts__desc"><p><span>Base rate</span></p></div>
    <div class="posts__meta"><div class="posts__date"> <time datetime="2026-09-04">04.09.2026</time> </div></div>
  </div></div></div>
  <div class="posts__item"><div class="posts__inner"><div class="posts__info mt-0 w-100">
    <h3 class="posts__title"> <a href="/en/news/press-relizy/19982" >The base rate reduced to 16.75% after the summer meeting</a> </h3>
    <div class="posts__meta"><div class="posts__date"> <time datetime="2026-07-11">11.07.2026</time> </div></div>
  </div></div></div>
</div>
<footer><a href="mailto:press@example.kz">press@example.kz and other contact details</a></footer>
</body></html>"""

ARMENIA = """<html><body><div class="news__list-box">
<div class="news__item"><a class="news__link" href="https://www.cba.am/en/News/collector-coin/670/">
  <figure class="news__img-box"><img class="news__top-img" src="/images/1.jpg" alt="Issuance of a new collector coin"></figure>
  <span class="news__date font-medium">13.11.2026</span>
  <div class="news__text font-medium"> Issuance of a new collector coin of the Republic of Armenia</div></a></div>
<div class="news__item"><a class="news__link" href="https://www.cba.am/en/News/imf-staff-level/669/">
  <span class="news__date font-medium">12.11.2026</span>
  <div class="news__text font-medium">IMF and Armenia Reach Staff-Level Agreement on the Second Review</div></a></div>
</div></body></html>"""

# Главная страница нацбанка Киргизии: два блока новостей, у новостей нет заголовков (только начало
# текста), дата без года, а ссылка «Подробнее» вложена в пустую ссылку.
KYRGYZ = """<html lang="ru"><head><meta charset="utf-8"><title>Национальный банк</title></head><body>
<div class="block__news"><p class="news__title">Главные новости</p><div class="row news-list">
  <div class="col-md-3 news-element"><div class="news-date"> <div class="news-date">13-ноябрь</div> </div>
    <div class="news-content"><div class="news-text"> За нарушение требований законодательства и нормативных правовых актов Национального... </div>
      <div class="news-link"> <a href="#"><a href="newsout.jsp?item=31&lang=RUS&material=135045" >Подробнее...</a></a> </div></div></div>
  <div class="col-md-3 news-element"><div class="news-date"> <div class="news-date">30-декабрь</div> </div>
    <div class="news-content"><div class="news-text"> В Кыргызской Республике начала работу миссия Международного валютного фонда </div>
      <div class="news-link"> <a href="#"><a href="newsout.jsp?item=31&lang=RUS&material=134000" >Подробнее...</a></a> </div></div></div>
</div></div>
<div class="block__news"><p class="news__title">Новости финансового рынка</p><div class="row news-list">
  <div class="col-md-3 news-element"><div class="news-date"> <div class="news-date">13-ноябрь</div> </div>
    <div class="news-content"><div class="news-text"> По итогам аукциона по размещению нот Национального банка... </div>
      <div class="news-link"> <a href="#"><a href="newsout.jsp?item=30&lang=RUS&material=135043" >Подробнее...</a></a> </div></div></div>
</div></div></body></html>"""


def rules(**kw):
    return validate_config(kw)


# ----------------------------------------------------------------------------- дерево и позиции


def test_tree_keeps_exact_source_positions():
    root = parse_html(NBK)
    items = select(root, "div.posts__item")
    assert len(items) == 3
    fragment = NBK[items[0].start:items[0].end]
    assert fragment.startswith('<div class="posts__item">') and fragment.endswith("</div>")
    assert fragment.count("<div") == fragment.count("</div>")
    assert "20503" in fragment and "20266" not in fragment
    time = select_one(items[0], "time")
    assert NBK[time.start:time.end] == '<time datetime="2026-10-23">23.10.2026</time>'
    assert time.get("datetime") == "2026-10-23" and time.text() == "23.10.2026"


def test_tree_tolerates_unclosed_and_stray_tags():
    html = "<ul><li>one<li>two <b>bold</li><li>three</ul></div><p>after<p>second<table><tr><td>a<td>b<tr><td>c</table>"
    root = parse_html(html)
    assert [li.text() for li in select(root, "li")] == ["one", "two bold", "three"]
    assert [p.text() for p in select(root, "p")][0] == "after"
    assert [td.text() for td in select(root, "td")] == ["a", "b", "c"]
    assert len(select(root, "tr")) == 2
    assert parse_html("").children == [] and select(parse_html("plain text"), "a") == []


def test_text_skips_scripts_and_normalizes_whitespace():
    root = parse_html("<div>Rate&nbsp;cut <script>var x = 'hidden';</script><style>p{}</style>\n to <b>4%</b><br>today</div>")
    assert select_one(root, "div").text() == "Rate cut to 4% today"


# ----------------------------------------------------------------------------- селекторы


@pytest.mark.parametrize(("selector", "expected"), [
    ("time", 3),
    ("div.posts__item", 3),
    ("div.posts__info.mt-0", 3),
    ("h3.posts__title a", 3),
    ("h3.posts__title > a", 3),
    ("div.posts > a", 0),                 # прямой потомок, а ссылки лежат глубже
    ("div.posts a", 3),
    ("a[href^='/en/news/press-relizy/']", 3),
    ("a[href$='20503']", 1),
    ("a[href*=strategy], a[href*=schedule]", 2),
    ("time[datetime='2026-09-04']", 1),
    ("a.mobile-menu__link", 3),
    ("nav a, footer a", 4),
    ("[datetime]", 3),
    ("*", len(list(parse_html(NBK).iter()))),
])
def test_selectors(selector, expected):
    assert len(select(parse_html(NBK), selector)) == expected


@pytest.mark.parametrize("bad", ["", "   ", "div >", "> div", "div..x", "a[href", "div:first-child", "a b > > c"])
def test_invalid_selectors_are_rejected(bad):
    with pytest.raises(SelectorError):
        compile_selector(bad)


# ----------------------------------------------------------------------------- разбор списка


def test_listing_with_date_attribute_and_fragments():
    body = NBK.encode("utf-8")
    feed = parse_listing(body, "text/html; charset=utf-8", rules(item="div.posts__item", link="h3.posts__title a", date="time", date_attr="datetime"))
    assert feed.ok and feed.format == "html" and feed.language == "en" and feed.title.startswith("Press releases")
    assert [e.title for e in feed.entries] == [
        "Base rate lowered to 15.75%", "The base rate was lowered to 16.25% following the forecast round",
        "The base rate reduced to 16.75% after the summer meeting"]
    first = feed.entries[0]
    assert first.link == "/en/news/press-relizy/20503" and first.published_iso == "2026-10-23" and first.published_raw == "2026-10-23"
    # фрагмент — дословный участок страницы, смещения указаны в байтах снимка
    assert body[first.raw_start:first.raw_end].decode("utf-8") == first.raw_fragment
    assert first.raw_fragment.startswith('<div class="posts__item">') and "20266" not in first.raw_fragment


def test_listing_where_the_link_is_the_item_and_dates_are_dotted():
    feed = parse_listing(ARMENIA.encode(), None, rules(item="a.news__link", title="div.news__text", date="span.news__date"))
    assert [(e.title, e.published_iso, e.link) for e in feed.entries] == [
        ("Issuance of a new collector coin of the Republic of Armenia", "2026-11-13", "https://www.cba.am/en/News/collector-coin/670/"),
        ("IMF and Armenia Reach Staff-Level Agreement on the Second Review", "2026-11-12", "https://www.cba.am/en/News/imf-staff-level/669/")]
    assert feed.entries[0].published_raw == "13.11.2026"  # как показал источник


def test_listing_defaults_find_first_link_and_date_in_text():
    html = """<ul class="list"><li><span>12 November 2026</span> <a href="/pr/1">Statement on the reserve requirement ratio</a></li>
              <li><a href="#top">up</a><a href="/pr/2" title="Full title from attribute"></a> 2026年11月10日</li>
              <li>no link here, 2026-11-01</li></ul>"""
    feed = parse_listing(html.encode(), None, rules(item="ul.list > li"))
    assert [(e.title, e.link, e.published_iso) for e in feed.entries] == [
        ("Statement on the reserve requirement ratio", "/pr/1", "2026-11-12"),
        ("Full title from attribute", "/pr/2", "2026-11-10")]
    assert "Пропущено элементов без подходящей ссылки: 1" in feed.warning


def test_items_without_a_title_are_skipped_not_invented():
    # реальный случай с сайта нацбанка Таджикистана: карточка новости с пустым заголовком и текстом
    html = """<div class="card"><a href="/en/news/651059/"><img alt="no_photo.png" src="/logo.png"></a>
                <h6 class="card-title"><a href="/en/news/651059/" class="nav-link"> </a></h6><p class="card-text"> </p>
                <div class="views">09.11.2026 </div><div class="stats">0</div></div>
              <div class="card"><h6 class="card-title"><a href="/en/news/650871/">Results of foreign exchange interventions</a></h6>
                <div class="views">11.11.2026 </div></div>
              <div class="banner"><a href="/en/report/"><img src="/r.png" alt="Financial Stability Report 2026"></a></div>"""
    feed = parse_listing(html.encode(), None, rules(item="div.card", link="h6.card-title a", date="div.views"))
    assert [(e.title, e.published_iso) for e in feed.entries] == [("Results of foreign exchange interventions", "2026-11-11")]
    assert feed.warning == "Пропущено элементов без заголовка: 1"
    # ссылка-картинка: заголовок берётся из alt
    banner = parse_listing(html.encode(), None, rules(item="div.banner"))
    assert [e.title for e in banner.entries] == ["Financial Stability Report 2026"]
    nothing = parse_listing(html.encode(), None, rules(item="div.stats, p.card-text"))
    assert not nothing.ok and "с заголовком" in nothing.error


def test_listing_options_pattern_limit_format_summary_and_duplicates():
    html = "".join(
        f'<div class="row"><a href="/news/{i}.html">Announcement number {i} about payment systems</a>'
        f'<em>{i:02d}/11/2026</em><p class="d">Summary {i}</p></div>' for i in range(1, 8)
    ) + '<div class="row"><a href="/about/team.html">About the press office team</a><em>01/01/2026</em></div>' \
        '<div class="row"><a href="/news/1.html">Announcement number 1 about payment systems</a><em>01/11/2026</em></div>'
    feed = parse_listing(html.encode(), None, rules(item="div.row", date="em", date_format="%d/%m/%Y", summary="p.d",
                                                    link_pattern=r"^/news/\d+\.html$", limit=5))
    assert len(feed.entries) == 5 and [e.link for e in feed.entries][:2] == ["/news/1.html", "/news/2.html"]
    assert feed.entries[2].published_iso == "2026-11-03" and feed.entries[2].summary_html == "Summary 3"
    everything = parse_listing(html.encode(), None, rules(item="div.row", link_pattern=r"^/news/"))
    assert len(everything.entries) == 7  # повтор той же ссылки и страница «О нас» не попали
    assert everything.warning is None    # отбор по link_pattern задан намеренно — предупреждать не о чем


def test_day_and_month_only_dates_get_a_year_and_are_marked_as_inferred():
    config = rules(item="div.news-element", title="div.news-text", date="div.news-date", date_without_year=True,
                   link="a[href*='newsout.jsp']", link_pattern=r"[?&]item=31(&|$)")
    feed = parse_listing(KYRGYZ.encode(), None, config, today=date(2026, 11, 15))
    assert [(e.published_iso, e.published_raw, e.published_basis, e.link) for e in feed.entries] == [
        ("2026-11-13", "13-ноябрь", "inferred_year", "newsout.jsp?item=31&lang=RUS&material=135045"),
        ("2025-12-30", "30-декабрь", "inferred_year", "newsout.jsp?item=31&lang=RUS&material=134000")]  # декабрь ещё не наступил
    assert feed.entries[0].title == "За нарушение требований законодательства и нормативных правовых актов Национального..."
    assert feed.warning is None  # блок с аукционами (item=30) отсечён правилом, а не потерян
    assert feed.entries[0].raw_fragment.startswith('<div class="col-md-3 news-element">')

    # без правила год не подбирается: дата остаётся неразобранной, но показанный источником текст сохраняется
    plain = parse_listing(KYRGYZ.encode(), None, rules(item="div.news-element", title="div.news-text", date="div.news-date",
                                                       link="a[href*='newsout.jsp']"), today=date(2026, 11, 15))
    assert [(e.published_iso, e.published_basis) for e in plain.entries] == [(None, None)] * 3
    assert plain.entries[0].published_raw == "13-ноябрь"

    # полная дата в том же элементе важнее правила: вывод о годе не нужен
    full = parse_listing(KYRGYZ.replace("13-ноябрь", "13 ноября 2024").encode(), None, config, today=date(2026, 11, 15))
    assert (full.entries[0].published_iso, full.entries[0].published_basis) == ("2024-11-13", None)


def test_byte_offsets_for_non_utf8_pages():
    html = ('<html><head><meta charset="windows-1251"><title>Пресс-релизы</title></head><body>'
            '<div class="n"><a href="/ru/1">Решение по базовой ставке</a> 13 ноября 2026</div>'
            '<div class="n"><a href="/ru/2">Обзор инфляции</a> 12.11.2026</div></body></html>')
    body = html.encode("cp1251")
    feed = parse_listing(body, "text/html", rules(item="div.n"))
    assert [(e.title, e.published_iso) for e in feed.entries] == [("Решение по базовой ставке", "2026-11-13"), ("Обзор инфляции", "2026-11-12")]
    for entry in feed.entries:
        assert body[entry.raw_start:entry.raw_end].decode("cp1251") == entry.raw_fragment


def test_layout_change_is_an_error_not_an_empty_feed():
    missing = parse_listing(NBK.encode(), None, rules(item="div.news-card"))
    assert not missing.ok and "div.news-card" in missing.error and "вёрстка" in missing.error
    no_links = parse_listing(NBK.encode(), None, rules(item="div.posts__date"))
    assert not no_links.ok and "ни в одном нет подходящей ссылки" in no_links.error


@pytest.mark.parametrize(("raw", "message"), [
    (None, "item"), ({}, "item"), ({"item": ""}, "item"),
    ({"item": "div", "colour": "red"}, "неизвестные поля"),
    ({"item": "div >"}, "поле item"),
    ({"item": "div", "date": "a[href"}, "поле date"),
    ({"item": "div", "link_pattern": "("}, "link_pattern"),
    ({"item": "div", "date_format": "dd.mm.yyyy"}, "date_format"),
    ({"item": "div", "limit": 0}, "limit"), ({"item": "div", "limit": "many"}, "limit"),
    ({"item": "div", "date": "span", "date_without_year": "yes"}, "date_without_year"),
    ({"item": "div", "date_without_year": True}, "укажите также поле date"),
])
def test_rules_are_validated_with_clear_messages(raw, message):
    with pytest.raises(ValueError) as error:
        validate_config(raw)
    assert message in str(error.value)


def test_suggestions_point_at_the_publication_list_not_the_menu():
    found = suggest_listings(NBK.encode(), "text/html; charset=utf-8")
    assert found and found[0]["count"] == 3
    assert found[0]["samples"][0] == "Base rate lowered to 15.75%"
    assert len(select(parse_html(NBK), found[0]["item"])) == 3
    assert all("mobile-menu" not in s["item"] for s in found)
    armenia = suggest_listings(ARMENIA.encode(), None)
    assert armenia == [] or armenia[0]["count"] == 2  # двух ссылок мало для уверенной подсказки


@pytest.mark.parametrize(("text", "expected"), [
    ("Published 2026-11-13 10:00", "2026-11-13"),
    ("13.11.2026", "2026-11-13"),
    ("13 Nov 2026", "2026-11-13"),
    ("13 November, 2026", "2026-11-13"),
    ("November 13, 2026", "2026-11-13"),
    ("Sept. 3, 2026", "2026-09-03"),
    ("1st December 2026", "2026-12-01"),
    ("13 ноября 2026 г.", "2026-11-13"),
    ("2026年11月13日", "2026-11-13"),
    ("Issue 7 of 2026, released 5 May 2026 after the 30.04.2026 meeting", "2026-05-05"),
    ("11/13/2026", None),          # через косую черту — неоднозначно, нужен явный формат
    ("31.02.2026", None),
    ("No.28/249/DKom", None),
    ("", None), (None, None),
])
def test_find_date(text, expected):
    assert find_date(text) == expected


@pytest.mark.parametrize(("text", "today", "expected"), [
    ("13-November", date(2026, 11, 15), "2026-11-13"),
    ("13-ноябрь", date(2026, 11, 15), "2026-11-13"),
    ("13 ноября", date(2026, 11, 15), "2026-11-13"),
    ("Nov 13", date(2026, 11, 15), "2026-11-13"),
    ("November 13th", date(2026, 11, 15), "2026-11-13"),
    ("5 марта", date(2026, 11, 15), "2026-03-05"),
    ("30-December", date(2027, 1, 2), "2026-12-30"),    # увидено после Нового года — это прошлый год
    ("1 January", date(2026, 12, 31), "2027-01-01"),    # у источника уже новый год: допуск на разницу поясов
    ("17 November", date(2026, 11, 15), "2026-11-17"),  # край допуска в два дня
    ("20 November", date(2026, 11, 15), "2025-11-20"),  # дальше допуска — ближайшая прошедшая дата
    ("29 февраля", date(2027, 3, 1), None),             # в соседних годах такого дня нет
    ("31-June", date(2026, 7, 1), None),
    ("Top 10 Marketing trends", date(2026, 11, 15), None),
    ("May 2026", date(2026, 11, 15), None),
    ("13.11", date(2026, 11, 15), None),                # числом — неоднозначно, как и даты через косую черту
    ("", date(2026, 11, 15), None), (None, date(2026, 11, 15), None),
])
def test_find_day_month_takes_the_nearest_past_year(text, today, expected):
    assert find_day_month(text, today) == expected
