"""Разбор дат публикации из лент и приведение к UTC.

Ленты центробанков отдают даты в разных форматах, часто без часового пояса или только
датой без времени. Здесь фиксируется не только момент в UTC, но и основание: был ли пояс
указан источником или взят из реестра, и какова точность (дата или дата-время).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_tz
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc

# Аббревиатуры, которые email.utils не знает. Неоднозначные (IST, CST) сюда не включены —
# для них используется пояс института из реестра.
_TZ_ABBR_HOURS: dict[str, float] = {
    "JST": 9, "KST": 9, "HKT": 8, "SGT": 8, "CET": 1, "CEST": 2, "BST": 1, "WET": 0, "WEST": 1,
    "EET": 2, "EEST": 3, "MSK": 3, "AEST": 10, "AEDT": 11, "NZST": 12, "NZDT": 13,
}
_TRAILING_ABBR = re.compile(r"(?<![A-Za-z])([A-Z]{1,5})\s*$")
_NUMERIC_OFFSET = re.compile(r"[+-]\d{2}:?\d{2}\s*$")
# зоны, которые понимает сам RFC 822 (email.utils)
_RFC822_ZONES = frozenset({"UT", "UTC", "GMT", "Z", "AST", "ADT", "EST", "EDT", "CST", "CDT", "MST", "MDT", "PST", "PDT"})
_URL_DATE = re.compile(r"(?<!\d)(20[0-4]\d)[-_/]?(0[1-9]|1[0-2])[-_/]?(0[1-9]|[12]\d|3[01])(?!\d)")
_HAS_TIME = re.compile(r"\d{1,2}:\d{2}")
_AMPM = re.compile(r"\b(AM|PM)\b", re.I)
_ISO_LIKE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?))?\s*(Z|[+-]\d{2}:?\d{2})?$", re.I
)

_NAIVE_FORMATS = (
    "%A, %B %d, %Y - %H:%M",   # FCA: Tuesday, November 10, 2026 - 17:15
    "%b %d, %Y, %I:%M:%S %p",  # ЦБ Турции: Nov 6, 2026, 9:00:00 AM
    "%B %d, %Y, %I:%M:%S %p",
    "%b %d, %Y %I:%M %p",
    "%B %d, %Y %I:%M %p",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%d.%m.%Y %H:%M:%S",
    "%d.%m.%Y %H:%M",
    "%d/%m/%Y %H:%M",
    "%B %d, %Y",
    "%b %d, %Y",
    "%d %B %Y",
    "%d %b %Y",
    "%d.%m.%Y",
    "%d/%m/%Y",
    "%Y/%m/%d",
)

_MONTHS = {
    m: i for i, m in enumerate(
        ["january", "february", "march", "april", "may", "june", "july", "august",
         "september", "october", "november", "december"], start=1)
}
_DATE_DMY = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(" + "|".join(_MONTHS) + r")\s+(\d{4})\b", re.I)
_DATE_MDY = re.compile(r"\b(" + "|".join(_MONTHS) + r")\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", re.I)


@dataclass(frozen=True)
class ParsedDate:
    utc: datetime        # момент публикации в UTC
    local_iso: str       # как заявлено источником: дата или дата-время со смещением
    precision: str       # "datetime" | "date"
    basis: str           # "explicit_tz" | "assumed_tz:<пояс>"

    @property
    def local_date(self) -> date:
        return date.fromisoformat(self.local_iso[:10])


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso_utc(dt: datetime | None) -> str | None:
    """ISO 8601 в UTC с суффиксом Z (для API и экспорта)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _zone(name: str | None):
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return UTC


def _finish(dt: datetime, raw: str, default_tz: str | None) -> ParsedDate | None:
    """Доводит разобранное значение до результата: пояс, точность, проверка на здравость."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_zone(default_tz))
        basis = f"assumed_tz:{default_tz or 'UTC'}"
    else:
        basis = "explicit_tz"
    if not 1995 <= dt.year <= utcnow().year + 2:
        return None
    has_time = bool(_HAS_TIME.search(raw))
    midnight = dt.hour == 0 and dt.minute == 0 and dt.second == 0
    if not has_time or midnight:
        return ParsedDate(utc=dt.astimezone(UTC), local_iso=dt.date().isoformat(), precision="date", basis=basis)
    return ParsedDate(
        utc=dt.astimezone(UTC), local_iso=dt.replace(microsecond=0).isoformat(), precision="datetime", basis=basis
    )


def parse_datetime(raw: str | None, default_tz: str | None = "UTC") -> ParsedDate | None:
    """Разбирает дату из ленты. Возвращает None, если строка не распознана."""
    if not raw:
        return None
    s = " ".join(str(raw).split())
    if not s:
        return None

    # 1. ISO 8601
    m_iso = _ISO_LIKE.match(s)
    if m_iso:
        d_part, t_part, tz_part = m_iso.groups()
        iso = d_part + (f"T{t_part}" if t_part else "")
        if t_part and tz_part:
            iso += "+00:00" if tz_part.upper() == "Z" else (tz_part if ":" in tz_part else f"{tz_part[:3]}:{tz_part[3:]}")
        try:
            return _finish(datetime.fromisoformat(iso), s, default_tz)
        except ValueError:
            pass

    # 2. Форматы с AM/PM — раньше RFC 822, который молча теряет PM
    if _AMPM.search(s):
        for fmt in _NAIVE_FORMATS:
            if "%p" not in fmt:
                continue
            try:
                return _finish(datetime.strptime(s, fmt), s, default_tz)
            except ValueError:
                continue

    # 3. RFC 822 / RFC 2822
    try:
        tup = parsedate_tz(s)
    except (TypeError, ValueError, IndexError):
        tup = None
    if tup is not None:
        try:
            dt = datetime(*tup[:6])
        except (ValueError, TypeError):
            dt = None
        if dt is not None:
            # parsedate_tz подставляет смещение 0, когда пояса нет или он ему неизвестен,
            # поэтому наличие пояса определяем сами — иначе «18:10» по Мумбаи станет 18:10 UTC
            offset: int | None = None
            if _NUMERIC_OFFSET.search(s):
                offset = tup[9]
            else:
                m = _TRAILING_ABBR.search(s)
                abbr = m.group(1) if m else None
                if abbr in _TZ_ABBR_HOURS:
                    offset = int(_TZ_ABBR_HOURS[abbr] * 3600)
                elif abbr in _RFC822_ZONES:
                    offset = tup[9]
            if offset is not None:
                dt = dt.replace(tzinfo=timezone(timedelta(seconds=offset)))
            return _finish(dt, s, default_tz)

    # 4. Прочие встречающиеся форматы без пояса
    for fmt in _NAIVE_FORMATS:
        try:
            return _finish(datetime.strptime(s, fmt), s, default_tz)
        except ValueError:
            continue
    return None


def date_from_url(url: str | None, default_tz: str | None = "UTC") -> ParsedDate | None:
    """Дата вида ГГГГММДД из адреса страницы — запасной вариант, когда лента не дала даты.

    Результат помечается основанием inferred_from_url и в карточке показывается как неточный.
    """
    if not url:
        return None
    m = _URL_DATE.search(url)
    if not m:
        return None
    try:
        local = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=_zone(default_tz))
    except ValueError:
        return None
    if local > utcnow() + timedelta(days=2):
        return None
    return ParsedDate(utc=local.astimezone(UTC), local_iso=local.date().isoformat(), precision="date",
                      basis="inferred_from_url")


def event_time(parsed: ParsedDate | None, fallback: datetime) -> datetime:
    """Ключ хронологии. Для дат без времени — полночь UTC заявленной даты («плавающая» дата),
    чтобы карточка попадала в тот день, который указал источник."""
    if parsed is None:
        return fallback
    if parsed.precision == "date":
        d = parsed.local_date
        return datetime(d.year, d.month, d.day, tzinfo=UTC)
    return parsed.utc


_MONTH_PREFIX = {name[:3]: number for name, number in _MONTHS.items()}
_MONTHS_RU = {name: i for i, name in enumerate(
    ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
     "ноября", "декабря"], start=1)}
_EN_MONTH = r"(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
# (шаблон, порядок групп «год, месяц, день», способ чтения месяца)
_FIND_DATE = (
    (re.compile(r"(?<!\d)(20\d\d)[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)"), (1, 2, 3), "num"),
    (re.compile(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(20\d\d)(?!\d)"), (3, 2, 1), "num"),
    (re.compile(r"(?<!\d)(\d{1,2})(?:st|nd|rd|th)?\s+" + _EN_MONTH + r"\.?,?\s+(20\d\d)(?!\d)", re.I), (3, 2, 1), "en"),
    (re.compile(_EN_MONTH + r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d\d)(?!\d)", re.I), (3, 1, 2), "en"),
    (re.compile(r"(?<!\d)(\d{1,2})\s+(" + "|".join(_MONTHS_RU) + r")\s+(20\d\d)(?!\d)", re.I), (3, 2, 1), "ru"),
    (re.compile(r"(20\d\d)\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"), (1, 2, 3), "num"),
)


def find_date(text: str | None) -> str | None:
    """Первая однозначная дата в тексте в виде «ГГГГ-ММ-ДД» — для страниц со списками публикаций.

    Понимает 2026-11-13, 13.11.2026, 13 Nov 2026, November 13, 2026, 13 ноября 2026, 2026年11月13日.
    Даты через косую черту (13/11/2026 или 11/13/2026) неоднозначны и требуют явного формата.
    """
    best: tuple[int, date] | None = None
    for pattern, (gy, gm, gd), kind in _FIND_DATE:
        for m in pattern.finditer(text or ""):
            raw_month = m.group(gm)
            if kind == "num":
                month = int(raw_month)
            elif kind == "en":
                month = _MONTH_PREFIX.get(raw_month[:3].lower(), 0)
            else:
                month = _MONTHS_RU.get(raw_month.lower(), 0)
            try:
                found = date(int(m.group(gy)), month, int(m.group(gd)))
            except ValueError:
                continue
            if best is None or m.start() < best[0]:
                best = (m.start(), found)
            break
    return best[1].isoformat() if best else None


_MONTHS_RU_NOMINATIVE = {name: i for i, name in enumerate(
    ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь",
     "ноябрь", "декабрь"], start=1)}
_MONTHS_RU_ANY = {**_MONTHS_RU, **_MONTHS_RU_NOMINATIVE}
_RU_MONTH_ANY = "(" + "|".join(sorted(_MONTHS_RU_ANY, key=len, reverse=True)) + ")"
_DAY_MONTH_SEP = r"[\s\-–—]{1,3}"
# (шаблон, порядок групп «месяц, день», способ чтения месяца)
_FIND_DAY_MONTH = (
    (re.compile(r"(?<!\d)(\d{1,2})(?:st|nd|rd|th)?" + _DAY_MONTH_SEP + _EN_MONTH + r"(?![A-Za-z])", re.I), (2, 1), "en"),
    (re.compile(r"(?<![A-Za-z])" + _EN_MONTH + r"\.?" + _DAY_MONTH_SEP + r"(\d{1,2})(?:st|nd|rd|th)?(?!\d)", re.I),
     (1, 2), "en"),
    (re.compile(r"(?<!\d)(\d{1,2})" + _DAY_MONTH_SEP + _RU_MONTH_ANY + r"(?![а-яё])", re.I), (2, 1), "ru"),
)
YEAR_INFERENCE_TOLERANCE = timedelta(days=2)


def find_day_month(text: str | None, today: date | None = None) -> str | None:
    """Дата без года («13-November», «Nov 13», «13 ноября», «13-ноябрь») в виде «ГГГГ-ММ-ДД».

    Некоторые сайты в списке свежих новостей показывают только день и месяц. Год тогда берётся
    по дате получения: ближайшая дата не позже ``today`` (с допуском в два дня на разницу поясов).
    «30 декабря», увиденное 2 января, — это прошлый год. Такой результат — вывод, а не указание
    источника, поэтому вызывающий код помечает его основанием ``inferred_year``.
    """
    today = today or utcnow().date()
    best: tuple[int, int, int] | None = None
    for pattern, (gm, gd), kind in _FIND_DAY_MONTH:
        m = pattern.search(text or "")
        if m is None:
            continue
        raw_month = m.group(gm).lower()
        month = _MONTH_PREFIX.get(raw_month[:3], 0) if kind == "en" else _MONTHS_RU_ANY.get(raw_month, 0)
        if month and (best is None or m.start() < best[0]):
            best = (m.start(), month, int(m.group(gd)))
    if best is None:
        return None
    _, month, day = best
    for year in (today.year + 1, today.year, today.year - 1):
        try:
            candidate = date(year, month, day)
        except ValueError:  # 31 июня; 29 февраля в невисокосный год
            continue
        if candidate <= today + YEAR_INFERENCE_TOLERANCE:
            return candidate.isoformat()
    return None


def extract_mentioned_date(text: str) -> date | None:
    """Последняя дата вида «10 November 2026» / «November 10, 2026» в тексте.

    Агрегаторы (например, BIS) публикуют выступление позже и указывают дату события в описании.
    """
    found: list[tuple[int, date]] = []
    for m in _DATE_DMY.finditer(text or ""):
        try:
            found.append((m.start(), date(int(m.group(3)), _MONTHS[m.group(2).lower()], int(m.group(1)))))
        except ValueError:
            continue
    for m in _DATE_MDY.finditer(text or ""):
        try:
            found.append((m.start(), date(int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2)))))
        except ValueError:
            continue
    if not found:
        return None
    return max(found, key=lambda x: x[0])[1]
