"""Дедупликация: поиск материала, с которым новый образует один инфоповод.

Правила детерминированы и объяснимы — у каждой склейки есть причина и оценка, а аналитик
может её отменить. Приоритет отдан точности: лучше оставить два похожих материала раздельно,
чем скрыть самостоятельную публикацию внутри чужой карточки.

  R1 url           — та же каноническая ссылка (одна публикация в нескольких лентах);
  R2 lang_variant  — та же страница на другом языке (ссылки отличаются только языковым маркером)
                     либо одновременный перевод по другому адресу (R2б, единственный кандидат);
  R3 content       — тот же институт, тот же день, идентичные заголовок и текст;
  R4 near_dup      — тот же институт, тот же день, почти идентичный заголовок, те же числа;
  R5 aggregator    — перепубликация агрегатором (BIS) материала первоисточника.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from .classify import Term, compile_term
from .models import Institution, Item, Source
from .timeutil import extract_mentioned_date

_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)

# Слова, не несущие различительной нагрузки в заголовках
_STOP = frozenset("""
a an the of and or to in on at for with by from as is are be its this that into over under about
speech remarks address keynote lecture statement by mr ms mrs dr prof professor governor deputy
president chair chairman vice member
der die das und von für mit des zur zum im den dem ein eine auf über bei nach
le la les des du et à au aux pour sur dans une un par en
el los las del y para por con una que
o os do da dos das e em um uma no na
il lo gli di della dei delle per che
""".split())


def title_tokens(title: str) -> list[str]:
    """Значимые токены заголовка: без пунктуации, регистра и служебных слов."""
    text = unicodedata.normalize("NFKC", title or "").casefold()
    out = []
    for tok in _TOKEN.findall(text):
        if tok in _STOP:
            continue
        if len(tok) == 1 and not tok.isdigit() and ord(tok) < 0x3000:
            continue
        out.append(tok)
    return out


def title_key(title: str) -> str:
    """Отсортированное множество токенов одной строкой — хранится в БД."""
    return " ".join(sorted(set(title_tokens(title))))


def numeric_tokens(tokens: Iterable[str]) -> frozenset[str]:
    return frozenset(t for t in tokens if any(ch.isdigit() for ch in t))


def jaccard(a: frozenset[str] | set[str], b: frozenset[str] | set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def containment(a: frozenset[str] | set[str], b: frozenset[str] | set[str]) -> float:
    """Доля меньшего множества, содержащаяся в большем."""
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def content_hash(title: str, summary: str) -> str:
    norm = lambda s: " ".join(unicodedata.normalize("NFKC", s or "").casefold().split())  # noqa: E731
    return hashlib.sha256(f"{norm(title)}\n{norm(summary)}".encode("utf-8")).hexdigest()


# ----------------------------------------------------------------------------- сравнение


@dataclass(frozen=True)
class Probe:
    """Облегчённое представление материала для сравнения."""

    id: int | None
    event_id: int | None
    institution_id: int
    aggregator: bool
    url_key: str
    url_lang_key: str
    language: str
    tokens: frozenset[str]
    summary: str
    content_hash: str
    published_at: datetime | None
    local_date: date | None
    first_seen_at: datetime
    precise: bool = False  # источник указал время публикации, а не только дату
    truncated: bool = False  # заголовок обрезан источником: оканчивается многоточием


@dataclass(frozen=True)
class Match:
    item_id: int
    event_id: int
    reason: str
    score: float
    detail: str


def probe_of(item: Item, aggregator: bool) -> Probe:
    local = None
    if item.published_local:
        try:
            local = date.fromisoformat(item.published_local[:10])
        except ValueError:
            local = None
    return Probe(
        id=item.id, event_id=item.event_id, institution_id=item.institution_id, aggregator=aggregator,
        url_key=item.url_key or "", url_lang_key=item.url_lang_key or "", language=item.language or "und",
        tokens=frozenset((item.title_key or "").split()), summary=item.summary or "",
        content_hash=item.content_hash or "", published_at=item.published_at, local_date=local,
        first_seen_at=item.first_seen_at, precise=item.published_precision == "datetime",
        truncated=(item.title or "").rstrip().endswith(("...", "…")),
    )


def _hours_apart(a: Probe, b: Probe) -> float:
    if a.published_at and b.published_at:
        return abs((a.published_at - b.published_at).total_seconds()) / 3600
    return abs((a.first_seen_at - b.first_seen_at).total_seconds()) / 3600


def _same_day_or_close(a: Probe, b: Probe, hours: float) -> bool:
    if a.local_date and b.local_date and a.local_date == b.local_date:
        return True
    if a.published_at and b.published_at:
        return _hours_apart(a, b) <= hours
    # у кого-то нет даты: опираемся на время получения
    return abs((a.first_seen_at - b.first_seen_at).total_seconds()) <= 24 * 3600


def rule_same_url(new: Probe, old: Probe) -> tuple[str, float, str] | None:
    if not new.url_key or new.url_key != old.url_key:
        return None
    # одна ссылка у материалов с разными заголовками — признак общей «заглушки», а не дубля
    if new.tokens and old.tokens and jaccard(new.tokens, old.tokens) < 0.5:
        return None
    return "url", 1.0, "Совпадает каноническая ссылка на первоисточник"


def rule_lang_variant(new: Probe, old: Probe) -> tuple[str, float, str] | None:
    if new.institution_id != old.institution_id:
        return None
    if not new.url_lang_key or new.url_lang_key != old.url_lang_key or new.url_key == old.url_key:
        return None
    if new.language == old.language:
        return None
    if _hours_apart(new, old) > 72:
        return None
    return "lang_variant", 1.0, f"Та же страница на другом языке: {old.language} ↔ {new.language}"


def rule_simultaneous_translation(new: Probe, old: Probe) -> tuple[str, float, str] | None:
    """Тот же материал на другом языке по другому адресу (переведён и сам адрес страницы).

    Признаки: тот же институт, публикация в ту же минуту, разные языки, одинаковые числа и
    не менее двух общих значимых слов (имена, названия, годы переводом не меняются).
    Правило применяется, только если такой кандидат единственный — см. find_match.
    """
    if new.institution_id != old.institution_id or new.aggregator or old.aggregator:
        return None
    if new.language == old.language or "und" in (new.language, old.language):
        return None
    if not (new.precise and old.precise and new.published_at and old.published_at):
        return None
    if abs((new.published_at - old.published_at).total_seconds()) > 60:
        return None
    shared = new.tokens & old.tokens
    if len(shared) < 2 or numeric_tokens(new.tokens) != numeric_tokens(old.tokens):
        return None
    words = ", ".join(sorted(shared)[:6])
    return "lang_variant", 0.8, f"Опубликовано одновременно на другом языке ({old.language} ↔ {new.language}); общие слова: {words}"


def rule_same_institution(new: Probe, old: Probe) -> tuple[str, float, str] | None:
    if new.institution_id != old.institution_id:
        return None
    if not _same_day_or_close(new, old, hours=12):
        return None
    a, b = new.tokens, old.tokens
    if not a or not b:
        return None
    if numeric_tokens(a) != numeric_tokens(b):
        return None
    exact = bool(new.content_hash) and new.content_hash == old.content_hash
    if (new.truncated or old.truncated) and not (exact and len(new.summary) >= 40):
        # Заголовок обрезан источником (вместо заголовка — начало текста): совпало только видимое
        # начало. Разные сообщения с одинаковым зачином не склеиваем без совпавшего текста.
        return None
    score = 1.0 if a == b else jaccard(a, b)
    if min(len(a), len(b)) < 3:
        # слишком общий заголовок («Press release») — только при дословно совпавшем тексте
        if exact and len(new.summary) >= 40:
            return "content", 1.0, "Идентичные заголовок и текст"
        return None
    if a != b and (score < 0.9 or min(len(a), len(b)) < 4):
        return None
    if not exact and len(new.summary) >= 80 and len(old.summary) >= 80:
        sa, sb = frozenset(title_tokens(new.summary)), frozenset(title_tokens(old.summary))
        if jaccard(sa, sb) < 0.5:
            return None
    if exact:
        return "content", 1.0, "Идентичные заголовок и текст"
    return "near_dup", round(score, 2), f"Заголовки совпадают на {round(score * 100)}%, даты и числа одинаковы"


def rule_aggregator(
    agg: Probe, prim: Probe, mentioned: frozenset[int], event_date: date | None
) -> tuple[str, float, str] | None:
    """agg — материал агрегатора, prim — материал первоисточника."""
    a, b = agg.tokens, prim.tokens
    small = min(len(a), len(b))
    if small < 3 or numeric_tokens(a) != numeric_tokens(b):
        return None
    inst_known = bool(mentioned)
    if inst_known and prim.institution_id not in mentioned:
        return None
    date_ok = False
    if event_date is not None and prim.local_date is not None:
        if abs((prim.local_date - event_date).days) > 2:
            return None
        date_ok = True
    elif agg.published_at and prim.published_at:
        lag_days = (agg.published_at - prim.published_at).total_seconds() / 86400
        if not -1 <= lag_days <= 30:
            return None
    strong_context = date_ok and inst_known
    need_c, need_tokens = (0.85, 3) if strong_context else (0.95, 5)
    c, j = containment(a, b), jaccard(a, b)
    if small < need_tokens or c < need_c or j < 0.5:
        return None
    parts = [f"заголовок совпадает на {round(c * 100)}%"]
    if date_ok:
        parts.append(f"дата события {event_date.isoformat()}")
    if inst_known:
        parts.append("институт назван в тексте")
    return "aggregator", round(c, 2), "Перепубликация агрегатором: " + ", ".join(parts)


# ----------------------------------------------------------------------------- институты в тексте


class AliasIndex:
    """Поиск упоминаний институтов реестра в тексте (для сопоставления перепубликаций)."""

    def __init__(self, institutions: Sequence[Institution]) -> None:
        by_alias: dict[str, tuple[Term, set[int]]] = {}
        for inst in institutions:
            for alias in list(inst.aliases or []) + [inst.name]:
                alias = (alias or "").strip()
                if len(alias) < 3:
                    continue
                key = alias.casefold()
                if key not in by_alias:
                    by_alias[key] = (compile_term(alias), set())
                by_alias[key][1].add(inst.id)
        self._entries = list(by_alias.values())

    def mentioned(self, text: str) -> frozenset[int]:
        if not text:
            return frozenset()
        lower = text.lower()
        found: set[int] = set()
        for term, ids in self._entries:
            if term.find(text, lower, 1):
                found |= ids
        return frozenset(found)


# ----------------------------------------------------------------------------- поиск в БД


def _candidates(db: Session, stmt, limit: int = 400) -> list[tuple[Item, bool]]:  # noqa: ANN001
    rows = db.execute(stmt.limit(limit)).all()
    return [(row[0], row[1] == "aggregator") for row in rows]


def _translation_candidates(db: Session, item: Item, is_agg: bool) -> list[tuple[Item, tuple[str, float, str]]]:
    probe = probe_of(item, is_agg)
    minute = timedelta(seconds=60)
    stmt = (
        select(Item, Source.origin)
        .join(Source, Source.id == Item.source_id)
        .where(
            Item.id != item.id, Item.event_id.is_not(None), Item.event_id != item.event_id,
            Item.no_auto_merge.is_(False), Item.institution_id == item.institution_id,
            Item.language != item.language,
            Item.published_at.between(item.published_at - minute, item.published_at + minute),
        )
        .order_by(Item.id)
    )
    out = []
    for old, old_agg in _candidates(db, stmt, 50):
        verdict = rule_simultaneous_translation(probe, probe_of(old, old_agg))
        if verdict:
            out.append((old, verdict))
    return out


def find_translation(db: Session, item: Item, source: Source) -> Match | None:
    """R2б: одновременный перевод по другому адресу.

    Вызывается после загрузки всей порции ленты, поэтому результат не зависит от порядка
    записей. Склейка происходит только при взаимной однозначности: у материала один кандидат,
    у кандидата — только этот материал, и в карточке кандидата ещё нет версии на этом языке.
    """
    if (item.no_auto_merge or item.event_id is None or item.published_at is None
            or item.published_precision != "datetime" or item.language == "und"):
        return None
    is_agg = source.origin == "aggregator"
    found = _translation_candidates(db, item, is_agg)
    if not found or len({old.event_id for old, _ in found}) != 1:
        return None
    old, verdict = found[0]
    taken = db.scalar(select(Item.id).where(Item.event_id == old.event_id, Item.language == item.language).limit(1))
    if taken is not None:
        return None
    back = _translation_candidates(db, old, False)
    if {candidate.event_id for candidate, _ in back} != {item.event_id}:
        return None
    return Match(item_id=old.id, event_id=old.event_id, reason=verdict[0], score=verdict[1], detail=verdict[2])


def find_match(db: Session, item: Item, source: Source, aliases: AliasIndex) -> Match | None:
    """Ищет материал, с которым ``item`` образует один инфоповод. None — новый инфоповод."""
    is_agg = source.origin == "aggregator"
    new = probe_of(item, is_agg)
    base = (
        select(Item, Source.origin)
        .join(Source, Source.id == Item.source_id)
        .where(Item.id != item.id, Item.event_id.is_not(None), Item.no_auto_merge.is_(False))
    )

    def hit(old_item: Item, verdict: tuple[str, float, str]) -> Match:
        return Match(item_id=old_item.id, event_id=old_item.event_id, reason=verdict[0], score=verdict[1], detail=verdict[2])

    # R1 — та же ссылка
    if new.url_key and "/" in new.url_key.rstrip("/"):
        for old, old_agg in _candidates(db, base.where(Item.url_key == new.url_key).order_by(Item.id), 10):
            verdict = rule_same_url(new, probe_of(old, old_agg))
            if verdict:
                return hit(old, verdict)

    # R2 — языковая версия
    if new.url_lang_key:
        stmt = base.where(
            Item.url_lang_key == new.url_lang_key, Item.institution_id == item.institution_id
        ).order_by(Item.id)
        for old, old_agg in _candidates(db, stmt, 10):
            verdict = rule_lang_variant(new, probe_of(old, old_agg))
            if verdict:
                return hit(old, verdict)

    # R3/R4 — тот же институт, тот же день
    anchor = item.published_at or item.first_seen_at
    stmt = base.where(Item.institution_id == item.institution_id)
    if item.published_at:
        stmt = stmt.where(Item.published_at.between(anchor - timedelta(hours=36), anchor + timedelta(hours=36)))
    else:
        stmt = stmt.where(Item.first_seen_at >= anchor - timedelta(hours=24))
    best: tuple[Item, tuple[str, float, str]] | None = None
    for old, old_agg in _candidates(db, stmt.order_by(Item.id)):
        verdict = rule_same_institution(new, probe_of(old, old_agg))
        if verdict and (best is None or verdict[1] > best[1][1]):
            best = (old, verdict)
            if verdict[1] >= 1.0:
                break
    if best:
        return hit(*best)

    # R5 — агрегатор ↔ первоисточник (в обе стороны)
    if item.published_at:
        if is_agg:
            lo, hi = anchor - timedelta(days=45), anchor + timedelta(days=2)
            stmt = base.where(Source.origin != "aggregator", Item.published_at.between(lo, hi))
            mentioned = aliases.mentioned(f"{item.title}. {item.summary}")
            event_date = extract_mentioned_date(item.summary or "")
            best_agg: tuple[Item, tuple[str, float, str]] | None = None
            for old, _ in _candidates(db, stmt.order_by(Item.id), 5000):
                verdict = rule_aggregator(new, probe_of(old, False), mentioned, event_date)
                if verdict and (best_agg is None or verdict[1] > best_agg[1][1]):
                    best_agg = (old, verdict)
            if best_agg:
                return hit(*best_agg)
        else:
            lo, hi = anchor - timedelta(days=2), anchor + timedelta(days=45)
            stmt = base.where(Source.origin == "aggregator", Item.published_at.between(lo, hi))
            best_prim: tuple[Item, tuple[str, float, str]] | None = None
            for old, _ in _candidates(db, stmt.order_by(Item.id), 5000):
                old_probe = probe_of(old, True)
                if containment(old_probe.tokens, new.tokens) < 0.85:
                    continue  # дешёвый отсев до разбора текста агрегатора
                mentioned = aliases.mentioned(f"{old.title}. {old.summary}")
                event_date = extract_mentioned_date(old.summary or "")
                verdict = rule_aggregator(old_probe, new, mentioned, event_date)
                if verdict and (best_prim is None or verdict[1] > best_prim[1][1]):
                    best_prim = (old, verdict)
            if best_prim:
                return hit(*best_prim)
    return None
