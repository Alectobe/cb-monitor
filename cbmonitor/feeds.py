"""Разбор лент RSS/Atom.

Помимо полей записи извлекается её дословный XML-фрагмент со смещениями в сыром снимке:
сохранённый фрагмент можно сверить с файлом снимка байт в байт.
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass, field

import feedparser

_ENTRY_RE = re.compile(rb"<(item|entry)(?=[\s>/])[^>]*>.*?</\1\s*>", re.S | re.I)


@dataclass
class RawEntry:
    title: str = ""
    link: str | None = None
    guid: str | None = None
    summary_html: str = ""
    published_raw: str | None = None  # дата так, как её показал источник
    published_iso: str | None = None  # та же дата, уже распознанная (для страниц со списками)
    published_basis: str | None = None  # особое основание даты, например inferred_year (год не указан в списке)
    categories: list[str] = field(default_factory=list)
    raw_fragment: str | None = None
    raw_start: int | None = None
    raw_end: int | None = None


@dataclass
class ParsedFeed:
    ok: bool
    format: str = ""
    title: str = ""
    language: str | None = None
    entries: list[RawEntry] = field(default_factory=list)
    warning: str | None = None
    error: str | None = None


def _best_link(entry) -> str | None:  # noqa: ANN001
    link = entry.get("link")
    if link:
        return link
    for candidate in entry.get("links", []) or []:
        if candidate.get("rel", "alternate") == "alternate" and candidate.get("href"):
            return candidate["href"]
    return None


def _best_summary(entry) -> str:  # noqa: ANN001
    summary = entry.get("summary") or ""
    for content in entry.get("content", []) or []:
        value = content.get("value") or ""
        if len(value) > len(summary):
            summary = value
    return summary


def parse_feed(body: bytes, content_type: str | None = None) -> ParsedFeed:
    headers = {"content-type": content_type} if content_type else None
    try:
        parsed = feedparser.parse(io.BytesIO(body), response_headers=headers)
    except Exception as exc:  # noqa: BLE001 — любой сбой парсера трактуем как нечитаемую ленту
        return ParsedFeed(ok=False, error=f"Не удалось разобрать ответ: {type(exc).__name__}: {exc}"[:300])

    if not parsed.entries and not parsed.get("version"):
        reason = str(parsed.get("bozo_exception", "") or "")[:200]
        return ParsedFeed(ok=False, error=f"Ответ не является лентой RSS/Atom. {reason}".strip())

    feed = ParsedFeed(
        ok=True,
        format=parsed.get("version") or "",
        title=(parsed.feed.get("title") or "").strip(),
        language=parsed.feed.get("language"),
    )
    if parsed.get("bozo"):
        exc = parsed.get("bozo_exception")
        # расхождение заявленной кодировки и нестандартный Content-Type на разбор не влияют
        benign = (feedparser.CharacterEncodingOverride, feedparser.NonXMLContentType)
        if not isinstance(exc, benign):
            feed.warning = f"Лента с нарушениями формата: {str(exc or '')[:200]}"

    fragments = [(m.start(), m.end()) for m in _ENTRY_RE.finditer(body)]
    aligned = len(fragments) == len(parsed.entries)
    encoding = parsed.get("encoding") or "utf-8"

    for index, entry in enumerate(parsed.entries):
        raw = RawEntry(
            title=entry.get("title") or "",
            link=_best_link(entry),
            guid=(entry.get("id") or None),
            summary_html=_best_summary(entry),
            published_raw=entry.get("published") or entry.get("updated") or entry.get("created") or None,
            categories=[t.get("term") for t in (entry.get("tags") or []) if t.get("term")][:20],
        )
        if aligned:
            start, end = fragments[index]
            raw.raw_start, raw.raw_end = start, end
            try:
                raw.raw_fragment = body[start:end].decode(encoding, errors="replace")
            except LookupError:
                raw.raw_fragment = body[start:end].decode("utf-8", errors="replace")
        feed.entries.append(raw)
    if not aligned and parsed.entries:
        note = "Дословные XML-фрагменты записей не выделены (нестандартная разметка)"
        feed.warning = f"{feed.warning}; {note}" if feed.warning else note
    return feed
