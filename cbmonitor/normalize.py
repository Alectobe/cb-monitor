"""Нормализация: канонические URL, очистка текста, определение языка."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

# ----------------------------------------------------------------------------- URL

_TRACKING_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_id", "utm_name",
    "gclid", "fbclid", "yclid", "msclkid", "mc_cid", "mc_eid", "_hsenc", "_hsmi", "mkt_tok",
    "igshid", "cmpid", "trk", "ref_src", "ref_url",
})
_LANG_PARAMS = frozenset({"lang", "language", "locale", "hl", "sprache", "com.dotmarketing.htmlpage.language"})
_LANG_CODES = (
    "en|de|fr|it|es|pt|ja|jp|zh|cn|ko|kr|ru|nl|sv|no|nb|nn|da|fi|pl|cs|hu|tr|ar|he|el|bg|ro|hr|sk|sl|"
    "et|lv|lt|ga|mt|uk|kk|uz|eng|chi|ger|fra"
)
_LANG_SEGMENT = re.compile(rf"^(?:{_LANG_CODES})(?:[-_][a-z]{{2,4}})?$", re.I)
_LANG_SUFFIX = re.compile(rf"\.(?:{_LANG_CODES})\.(html?|pdf|xml)$", re.I)


@dataclass(frozen=True)
class CanonicalUrl:
    url: str       # ссылка для перехода: без фрагмента и маркетинговых параметров
    key: str       # ключ точного совпадения: без схемы и www, параметры отсортированы
    lang_key: str  # ключ без языковых маркеров — одинаков у языковых версий одной страницы
    host: str      # хост в нижнем регистре, без www


def canonicalize_url(url: str | None, base: str | None = None) -> CanonicalUrl | None:
    """Приводит ссылку к каноническому виду. Возвращает None для не-http(s) и пустых ссылок."""
    if not url:
        return None
    raw = "".join(str(url).split())
    if not raw:
        return None
    if base:
        raw = urljoin(base, raw)
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return None
    host = parts.hostname.lower().rstrip(".")
    netloc = host
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"
    path = parts.path or "/"
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() not in _TRACKING_PARAMS]
    clean = urlunsplit((scheme, netloc, path, urlencode(query), ""))

    bare_host = netloc[4:] if netloc.startswith("www.") else netloc
    key_path = path.rstrip("/") or "/"
    key_query = urlencode(sorted(query))
    key = bare_host + key_path + (("?" + key_query) if key_query else "")

    segments = key_path.split("/")
    kept = [seg for i, seg in enumerate(segments) if not (0 < i <= 3 and _LANG_SEGMENT.match(seg))]
    lang_path = _LANG_SUFFIX.sub(r".\1", "/".join(kept)) or "/"
    lang_query = urlencode(sorted((k, v) for k, v in query if k.lower() not in _LANG_PARAMS))
    lang_key = bare_host + lang_path + (("?" + lang_query) if lang_query else "")

    return CanonicalUrl(url=clean, key=key, lang_key=lang_key, host=bare_host)


def host_matches(host: str, domains: list[str] | tuple[str, ...]) -> bool:
    """Принадлежит ли хост одному из официальных доменов института (с поддоменами)."""
    h = (host or "").lower().rstrip(".")
    for d in domains or ():
        d = d.lower().lstrip(".")
        if h == d or h.endswith("." + d):
            return True
    return False


# ----------------------------------------------------------------------------- текст

_BLOCK_TAGS = frozenset({
    "p", "div", "br", "li", "ul", "ol", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6",
    "section", "article", "blockquote", "dd", "dt", "hr", "pre",
})
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
_WS_INLINE = re.compile(r"[ \t\r\f\v  -​ 　]+")
_MANY_NEWLINES = re.compile(r"\n{3,}")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_LEADING_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}\s*[-–—:]\s+")


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def clean_text(value: str | None) -> str:
    """HTML → обычный текст: без тегов и скриптов, с нормализованными пробелами."""
    if not value:
        return ""
    text = str(value)
    if "<" in text or "&" in text:
        parser = _TextExtractor()
        try:
            parser.feed(text)
            parser.close()
            text = "".join(parser.parts)
        except Exception:  # noqa: BLE001 — повреждённая разметка: оставляем как есть, без тегов
            text = re.sub(r"<[^>]{0,500}>", " ", text)
    text = unicodedata.normalize("NFC", text)
    text = _CONTROL.sub("", text)
    lines = [_WS_INLINE.sub(" ", line).strip() for line in text.split("\n")]
    text = "\n".join(lines)
    return _MANY_NEWLINES.sub("\n\n", text).strip()


def clean_title(value: str | None) -> str:
    """Заголовок одной строкой; ведущая ISO-дата («2026-10-30 - …») убирается."""
    title = " ".join(clean_text(value).split())
    return _LEADING_ISO_DATE.sub("", title).strip()


def make_excerpt(text: str, limit: int = 2000) -> str:
    """Сохраняемый фрагмент: начало текста, обрезанное по границе предложения или слова."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    stop = max(cut.rfind(". "), cut.rfind(".\n"), cut.rfind("! "), cut.rfind("? "), cut.rfind("。"))
    if stop >= limit * 0.6:
        return cut[: stop + 1].rstrip() + " …"
    space = cut.rfind(" ")
    if space >= limit * 0.6:
        cut = cut[:space]
    return cut.rstrip() + " …"


# ----------------------------------------------------------------------------- язык

_STOPWORDS: dict[str, frozenset[str]] = {
    "en": frozenset("the of and to in on for with by at from is as its an this that are was will has have".split()),
    "de": frozenset("der die das und von für mit des zur zum im den dem ein eine auf über bei nach wird ist sich nicht auch".split()),
    "fr": frozenset("le la les des du et à au aux pour sur dans une un est par en que qui ne pas avec".split()),
    "es": frozenset("el la los las del y en para por con una un que sobre al se es su más como".split()),
    "pt": frozenset("o os as do da dos das e em para por com uma um que no na sobre ao não é são mais".split()),
    "it": frozenset("il lo i gli le di del della dei delle e in per con una un che sul sulla al alla è non più".split()),
    "nl": frozenset("de het een van en in op voor met aan door bij naar over is zijn niet ook wordt".split()),
    "sv": frozenset("och att det som för av på med är till den om har inte ett en från vid".split()),
    "tr": frozenset("ve bir bu için ile olarak da de daha göre ilişkin olan".split()),
}
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)


def _script_language(text: str) -> str | None:
    counts = {"ja": 0, "ko": 0, "zh": 0, "ru": 0, "ar": 0, "he": 0, "el": 0, "th": 0, "hi": 0}
    letters = 0
    for ch in text:
        if not ch.isalpha():
            continue
        letters += 1
        cp = ord(ch)
        if 0x3040 <= cp <= 0x30FF:
            counts["ja"] += 1
        elif 0xAC00 <= cp <= 0xD7AF or 0x1100 <= cp <= 0x11FF:
            counts["ko"] += 1
        elif 0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF:
            counts["zh"] += 1
        elif 0x0400 <= cp <= 0x04FF:
            counts["ru"] += 1
        elif 0x0600 <= cp <= 0x06FF:
            counts["ar"] += 1
        elif 0x0590 <= cp <= 0x05FF:
            counts["he"] += 1
        elif 0x0370 <= cp <= 0x03FF:
            counts["el"] += 1
        elif 0x0E00 <= cp <= 0x0E7F:
            counts["th"] += 1
        elif 0x0900 <= cp <= 0x097F:
            counts["hi"] += 1
    if not letters:
        return None
    # кана однозначно указывает на японский, даже если иероглифов больше
    if counts["ja"] and (counts["ja"] + counts["zh"]) / letters >= 0.3:
        return "ja"
    lang, n = max(counts.items(), key=lambda kv: kv[1])
    return lang if n / letters >= 0.3 else None


def normalize_lang_code(code: str | None) -> str | None:
    """«en-US», «eng», «de_DE» → «en», «en», «de»."""
    if not code:
        return None
    c = code.strip().lower().replace("_", "-").split("-")[0]
    aliases = {"eng": "en", "ger": "de", "deu": "de", "fra": "fr", "fre": "fr", "jpn": "ja", "jp": "ja",
               "chi": "zh", "zho": "zh", "cn": "zh", "kor": "ko", "kr": "ko", "rus": "ru", "ita": "it",
               "spa": "es", "por": "pt", "nld": "nl", "dut": "nl", "swe": "sv", "tur": "tr"}
    c = aliases.get(c, c)
    return c if 2 <= len(c) <= 3 else None


def detect_language(text: str, feed_lang: str | None = None, source_lang: str | None = None) -> tuple[str, str]:
    """Возвращает (код языка, основание). Основания: script, stopwords, feed, source_default, unknown."""
    text = text or ""
    script = _script_language(text)
    if script:
        # заголовок из одних иероглифов (без каны) неотличим от китайского — доверяем реестру
        declared = normalize_lang_code(source_lang) or normalize_lang_code(feed_lang)
        if script == "zh" and declared == "ja":
            return "ja", "script+source"
        return script, "script"

    words = [w.casefold() for w in _WORD.findall(text)]
    if len(words) >= 5:
        scores = {lang: sum(1 for w in words if w in stop) for lang, stop in _STOPWORDS.items()}
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        best, second = ranked[0], ranked[1]
        if best[1] >= 3 and best[1] >= second[1] * 1.5 and best[1] / len(words) >= 0.08:
            return best[0], "stopwords"

    declared = normalize_lang_code(source_lang)
    if declared:
        return declared, "source_default"
    feed = normalize_lang_code(feed_lang)
    if feed:
        return feed, "feed"
    return "und", "unknown"
