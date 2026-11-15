"""Извлечение основного текста из HTML-страницы первоисточника (без внешних зависимостей)."""
from __future__ import annotations

import codecs
import re
from html.parser import HTMLParser

_SKIP = frozenset({"head", "script", "style", "noscript", "template", "svg", "nav", "header", "footer",
                   "aside", "form", "button", "select", "iframe", "dialog"})
_BLOCK = frozenset({"p", "div", "br", "li", "ul", "ol", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6",
                    "section", "article", "main", "blockquote", "dd", "dt", "hr", "pre", "td", "th"})
_MAIN = frozenset({"main", "article"})
_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_\-]+)""", re.I)
_HEADER_CHARSET = re.compile(r"charset\s*=\s*\"?([A-Za-z0-9_\-]+)", re.I)
_WS = re.compile(r"[ \t\r\f\v  -​ 　]+")


# Текст ссылок помечается служебными символами, чтобы отличить строку-ссылку (пункт меню,
# «читать далее», хлебные крошки) от абзаца, в котором ссылка встречается по ходу текста.
_LINK_OPEN, _LINK_CLOSE = "", ""
_LINK_SPAN = re.compile(f"{_LINK_OPEN}([^{_LINK_OPEN}{_LINK_CLOSE}]*){_LINK_CLOSE}")
_LINK_LINE_SHARE = 0.8
# незаполненные вставки клиентских шаблонов («{{ item.date | formatDate }}») — разметка, а не текст
_TEMPLATE = re.compile(r"\{\{[^{}]*\}\}")


class _MainText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip: list[str] = []
        self._main: list[str] = []
        self._link = 0
        self.main_parts: list[str] = []
        self.body_parts: list[str] = []

    def _emit(self, text: str) -> None:
        self.body_parts.append(text)
        if self._main:
            self.main_parts.append(text)

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
        if tag == "body" and "head" in self._skip:
            self._skip.clear()  # <head> не закрыт: тело страницы начинается здесь
        if tag in _SKIP:
            self._skip.append(tag)
            return
        if self._skip:
            return
        if tag in _MAIN or any(k == "role" and (v or "").lower() == "main" for k, v in attrs):
            self._main.append(tag)
        if tag in _BLOCK:
            self._link = 0  # незакрытая ссылка не должна «съесть» следующие абзацы
            self._emit("\n")
        elif tag == "a":
            self._link += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in self._skip:
            while self._skip and self._skip.pop() != tag:
                pass
            return
        if self._skip:
            return
        if tag == "a":
            self._link = max(0, self._link - 1)
        if tag in _BLOCK:
            self._emit("\n")
        if self._main and self._main[-1] == tag:
            self._main.pop()

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._link and data.strip():
            data = _LINK_OPEN + data.replace("\n", " ") + _LINK_CLOSE
        self._emit(data)


def detect_charset(body: bytes, content_type: str | None) -> str:
    """Кодировка страницы: из заголовка Content-Type, затем из <meta charset>, иначе UTF-8."""
    charset = None
    if content_type:
        m = _HEADER_CHARSET.search(content_type)
        if m:
            charset = m.group(1)
    if not charset:
        m = _META_CHARSET.search(body[:4096])
        if m:
            charset = m.group(1).decode("ascii", "replace")
    if charset:
        try:
            return codecs.lookup(charset).name
        except LookupError:
            pass
    return "utf-8"


def decode_html(body: bytes, content_type: str | None) -> str:
    return body.decode(detect_charset(body, content_type), errors="replace")


def _lines(parts: list[str]) -> list[str]:
    """Строки текста без строк-ссылок: у пункта меню почти весь текст — ссылка, у абзаца — нет."""
    text = "".join(parts)
    out = []
    for raw in text.split("\n"):
        raw = _TEMPLATE.sub(" ", raw)
        linked = sum(len(_WS.sub(" ", span).strip()) for span in _LINK_SPAN.findall(raw))
        line = _WS.sub(" ", raw.replace(_LINK_OPEN, "").replace(_LINK_CLOSE, "")).strip()
        if line and linked < _LINK_LINE_SHARE * len(line):
            out.append(line)
    return out


def _parse(html: str) -> _MainText:
    parser = _MainText()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001 — повреждённая разметка: используем то, что успели собрать
        pass
    return parser


def extract_main_text(body: bytes, content_type: str | None = None) -> str:
    """Текст основной области страницы (<main>/<article>), без меню, шапки и подвала."""
    parser = _parse(decode_html(body, content_type))
    main = _lines(parser.main_parts)
    lines = main if sum(len(x) for x in main) >= 200 else _lines(parser.body_parts)
    # содержательные абзацы: достаточно длинные либо похожие на предложение
    prose = [x for x in lines if len(x) >= 60 or (len(x) >= 30 and x[-1:] in ".!?。:;")]
    chosen = prose if sum(len(x) for x in prose) >= 200 else lines
    return "\n".join(chosen).strip()


def html_fragment_text(html: str) -> str:
    """Текст заданного фрагмента страницы целиком — когда блок с публикацией указан правилами источника."""
    return "\n".join(_lines(_parse(html).body_parts)).strip()
