"""Выделение текста публикации со страницы первоисточника: без меню, заголовка окна и служебных блоков."""
from cbmonitor.htmllist import extract_page_text, validate_config
from cbmonitor.pagetext import extract_main_text, html_fragment_text

# Разметка повторяет сайт нацбанка Киргизии: меню свёрстано списком ссылок без <nav>,
# а текст новости вложен в страницу отдельным HTML-документом.
PAGE = """<!doctype html><html><head><title>Press release | Central Bank</title><style>p { margin: 0 }</style></head><body>
<div class="menu"><ul>
  <li><a href="/a">Policy on procurement of goods, works and services by the National Bank of the Republic</a></li>
  <li><a href="/b">Schedule of the Board meetings on the size of the policy rate for the next year</a></li>
  <li><a href="/c">Historical data on the operations of the National Bank in the foreign exchange market</a></li>
</ul></div>
<div class="content-text"><HTML><HEAD><TITLE></TITLE><STYLE type="text/css">BODY { color: #000 }</STYLE></HEAD><BODY>
<P>The licence of the exchange office was suspended from 11 to 25 November 2026 for violating the requirements of the legislation.</P>
<P>The decision follows an on-site inspection; details are published in the <a href="/register">register of licences</a> of the National Bank.</P>
</BODY></HTML></div>
<div class="about">The primary objective of the Bank shall be to achieve and maintain price stability and to support sustainability.</div>
<p><a href="/all">All news of the National Bank of the Republic for the current year and the archive</a></p>
</body></html>"""


def test_menu_links_and_window_title_do_not_get_into_the_text():
    text = extract_main_text(PAGE.encode(), "text/html; charset=utf-8")
    assert text.startswith("The licence of the exchange office was suspended")
    assert "Policy on procurement" not in text and "All news" not in text
    assert "Press release | Central Bank" not in text and "color" not in text
    # ссылка по ходу абзаца остаётся частью текста
    assert "published in the register of licences of the National Bank." in text
    # служебный абзац без ссылок автоматически от текста не отличить — для этого есть правило page_text
    assert "primary objective" in text


def test_page_text_rule_takes_only_the_publication_block():
    config = validate_config({"item": "a", "page_text": "div.content-text"})
    text = extract_page_text(PAGE.encode(), "text/html; charset=utf-8", config)
    assert text.startswith("The licence of the exchange office") and text.endswith("of the National Bank.")
    assert "primary objective" not in text and "Policy on procurement" not in text
    # блока на странице нет (другой шаблон, смена вёрстки) — None: текст будет выделен автоматически
    assert extract_page_text(b"<html><body><p>Other template</p></body></html>", None, config) is None
    assert extract_page_text(PAGE.encode(), None, validate_config({"item": "a"})) is None


def test_nested_matches_of_the_rule_are_not_repeated():
    html = "<div class='text'><p>Outer paragraph.</p><div class='text'><p>Inner paragraph.</p></div></div>"
    config = validate_config({"item": "a", "page_text": "div.text"})
    assert extract_page_text(html.encode(), None, config) == "Outer paragraph.\nInner paragraph."


def test_unclosed_head_and_unclosed_link_do_not_swallow_the_page():
    html = ("<html><head><title>T</title><body><p><a href='/x'>Unclosed link at the top of the page"
            "<p>First paragraph of the statement, long enough to be treated as prose by the extractor.</p>"
            "<p>Second paragraph of the statement, which is also long enough to be kept in the stored text.</p>"
            "<p>Third paragraph of the statement, which again is long enough to be kept in the stored text.</p></body></html>")
    text = extract_main_text(html.encode())
    assert text.count("paragraph of the statement") == 3 and "Unclosed link" not in text


def test_unrendered_client_templates_are_not_text():
    # страницы статистического портала ЦБ Венгрии отдают заготовки шаблонов, которые заполняет скрипт
    html = ("<main><p>The time series contain the aggregated data based on the semi-annual reporting of intermediaries. "
            "{{ dates.lastUpdateDate | formatDate }} {{ dates.nextUpdateDate | formatDate }}</p><p>{{ item.title }}</p></main>")
    assert html_fragment_text(html) == "The time series contain the aggregated data based on the semi-annual reporting of intermediaries."


def test_fragment_text_keeps_short_lines_but_not_bare_links():
    html = "<div><h2>Decision</h2><ul><li>Rate: 4%</li><li><a href='/pdf'>Download</a></li></ul></div>"
    assert html_fragment_text(html) == "Decision\nRate: 4%"
