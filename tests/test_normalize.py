import pytest

from cbmonitor.normalize import (
    canonicalize_url,
    clean_text,
    clean_title,
    detect_language,
    host_matches,
    make_excerpt,
)


def test_canonical_url_strips_tracking_fragment_and_normalizes_host():
    c = canonicalize_url(
        "HTTPS://WWW.ECB.europa.eu/press/pr/date/2026/html/ecb.pr261030.en.html?utm_source=rss&b=2&a=1#top"
    )
    assert c.url == "https://www.ecb.europa.eu/press/pr/date/2026/html/ecb.pr261030.en.html?b=2&a=1"
    assert c.key == "ecb.europa.eu/press/pr/date/2026/html/ecb.pr261030.en.html?a=1&b=2"
    assert c.lang_key == "ecb.europa.eu/press/pr/date/2026/html/ecb.pr261030.html?a=1&b=2"
    assert c.host == "ecb.europa.eu"


def test_same_page_reached_differently_has_one_key():
    a = canonicalize_url("https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm")
    b = canonicalize_url("http://federalreserve.gov:80/newsevents/pressreleases/monetary20261028a.htm/?utm_medium=x")
    assert a.key == b.key


def test_language_versions_share_lang_key_but_not_key():
    en = canonicalize_url("http://www.boj.or.jp/en/statistics/money/ms/ms2609.pdf")
    ja = canonicalize_url("http://www.boj.or.jp/statistics/money/ms/ms2609.pdf")
    assert en.key != ja.key
    assert en.lang_key == ja.lang_key
    snb_en = canonicalize_url("https://www.snb.ch/public/en/publications/pre_20261030")
    snb_de = canonicalize_url("https://www.snb.ch/public/de/publications/pre_20261030")
    assert snb_en.lang_key == snb_de.lang_key
    q_en = canonicalize_url("https://example.org/doc?id=7&lang=en")
    q_fr = canonicalize_url("https://example.org/doc?id=7&lang=fr")
    assert q_en.lang_key == q_fr.lang_key and q_en.key != q_fr.key


def test_different_documents_keep_different_lang_keys():
    a = canonicalize_url("https://www.boj.or.jp/en/statistics/money/ms/ms2609.pdf")
    b = canonicalize_url("https://www.boj.or.jp/en/statistics/money/ms/ms2610.pdf")
    assert a.lang_key != b.lang_key


@pytest.mark.parametrize("bad", ["", None, "javascript:alert(1)", "mailto:press@example.org", "ftp://x.org/a", "   ", "http://"])
def test_non_http_links_are_rejected(bad):
    assert canonicalize_url(bad) is None


def test_relative_link_resolved_against_feed_and_default_port_dropped():
    assert canonicalize_url("/a/b?x=1", base="https://x.org/feed.xml").url == "https://x.org/a/b?x=1"
    assert canonicalize_url("https://x.org:443/a").url == "https://x.org/a"
    assert canonicalize_url("https://x.org:8443/a").url == "https://x.org:8443/a"
    assert canonicalize_url(" https://x.org/a\n ").url == "https://x.org/a"


def test_host_matches_only_real_subdomains():
    domains = ["federalreserve.gov"]
    assert host_matches("federalreserve.gov", domains)
    assert host_matches("www.federalreserve.gov", domains)
    assert not host_matches("federalreserve.gov.evil.com", domains)
    assert not host_matches("notfederalreserve.gov", domains)
    assert not host_matches("", domains)


def test_clean_text_removes_markup_and_scripts():
    html = "<p>Hello&nbsp;<b>world</b> &amp; all</p><script>alert(1)</script><style>p{}</style><p>Next</p>"
    assert clean_text(html) == "Hello world & all\n\nNext"
    assert clean_text("plain  text\twith   spaces") == "plain text with spaces"
    assert clean_text(None) == ""


def test_clean_title_single_line_without_leading_iso_date():
    assert clean_title("2026-10-30 - Interim results of the\n Swiss National Bank") == "Interim results of the Swiss National Bank"
    assert clean_title("<b>Rate</b> decision") == "Rate decision"
    assert clean_title("2026 outlook") == "2026 outlook"


def test_make_excerpt_cuts_on_sentence_boundary():
    text = ("First sentence about policy. " * 30).strip()
    out = make_excerpt(text, 200)
    assert len(out) <= 202
    assert out.endswith(". …")
    assert make_excerpt("short", 200) == "short"


@pytest.mark.parametrize(
    ("text", "feed_lang", "source_lang", "expected"),
    [
        ("The Committee decided to maintain the target range for the federal funds rate and will continue to assess the data.",
         None, None, ("en", "stopwords")),
        ("Der EZB-Rat hat beschlossen, die Leitzinsen unverändert zu lassen, und wird die Daten für die Geldpolitik weiter prüfen.",
         "en", "en", ("de", "stopwords")),
        ("Aufstockung von zwei Anleihen des Bundes – Tenderergebnis", None, "de", ("de", "source_default")),
        ("マネーストック（9月）", None, "ja", ("ja", "script")),
        ("企業物価指数（9月）", None, "ja", ("ja", "script+source")),
        ("企業物価指数（9月）", None, None, ("zh", "script")),
        # лента Банка Кореи объявляет себя корейской, но текст английский — верим реестру
        ("Financial Market Trends in October 2026", "ko", "en", ("en", "source_default")),
        ("Ключевая ставка сохранена на прежнем уровне", None, None, ("ru", "script")),
        ("BC divulga Relatório de Poupança de outubro", "pt-BR", None, ("pt", "feed")),
        ("", None, None, ("und", "unknown")),
    ],
)
def test_detect_language(text, feed_lang, source_lang, expected):
    assert detect_language(text, feed_lang, source_lang) == expected
