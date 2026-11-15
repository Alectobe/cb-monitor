from datetime import date, datetime, timedelta, timezone

import pytest

from cbmonitor.timeutil import date_from_url, event_time, extract_mentioned_date, iso_utc, parse_datetime


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


# Строки взяты из реальных лент центробанков (ноябрь 2026).
@pytest.mark.parametrize(
    ("raw", "zone", "expected", "basis"),
    [
        ("Mon, 9 Nov 2026 21:00:00 GMT", "America/New_York", utc(2026, 11, 9, 21, 0), "explicit_tz"),
        ("Tue, 10 Nov 2026 17:45:00 +0100", "Europe/Berlin", utc(2026, 11, 10, 16, 45), "explicit_tz"),
        ("5 Nov 2026 11:00:00 -0500", "America/New_York", utc(2026, 11, 5, 16, 0), "explicit_tz"),
        ("2026-11-06T10:45+11:00", "Australia/Sydney", utc(2026, 11, 5, 23, 45), "explicit_tz"),
        ("2026-10-30T06:15:00Z", "Europe/Zurich", utc(2026, 10, 30, 6, 15), "explicit_tz"),
        ("Wed, 11 Nov 2026 08:50:00 +0900", "Asia/Tokyo", utc(2026, 11, 10, 23, 50), "explicit_tz"),
        ("Wed, 11 Nov 2026 17:00:00 JST", "Asia/Tokyo", utc(2026, 11, 11, 8, 0), "explicit_tz"),
        # без пояса: применяется пояс института из реестра, а не UTC
        ("Wed, 11 Nov 2026 18:10:00", "Asia/Kolkata", utc(2026, 11, 11, 12, 40), "assumed_tz:Asia/Kolkata"),
        # IST неоднозначна (Индия/Ирландия/Израиль) — тоже пояс реестра
        ("Wed, 11 Nov 2026 18:10:00 IST", "Asia/Kolkata", utc(2026, 11, 11, 12, 40), "assumed_tz:Asia/Kolkata"),
        ("Tuesday, November 10, 2026 - 17:15", "Europe/London", utc(2026, 11, 10, 17, 15), "assumed_tz:Europe/London"),
        ("Nov 6, 2026, 9:00:00 AM", "Europe/Istanbul", utc(2026, 11, 6, 6, 0), "assumed_tz:Europe/Istanbul"),
        ("Nov 6, 2026, 9:00:00 PM", "Europe/Istanbul", utc(2026, 11, 6, 18, 0), "assumed_tz:Europe/Istanbul"),
        ("2026-11-10 12:30:00 +0100", "UTC", utc(2026, 11, 10, 11, 30), "explicit_tz"),
    ],
)
def test_parse_real_feed_dates(raw, zone, expected, basis):
    parsed = parse_datetime(raw, zone)
    assert parsed is not None
    assert parsed.utc == expected
    assert parsed.basis == basis
    assert parsed.precision == "datetime"


@pytest.mark.parametrize(
    ("raw", "zone", "local_date", "expected_utc"),
    [
        ("Wed, 11 Nov 2026 00:00:00 +0800", "Asia/Hong_Kong", "2026-11-11", utc(2026, 11, 10, 16, 0)),
        ("2026-11-10T00:00:00Z", "Europe/Zurich", "2026-11-10", utc(2026, 11, 10, 0, 0)),
        ("2026-11-10", "Asia/Tokyo", "2026-11-10", utc(2026, 11, 9, 15, 0)),
        ("10 November 2026", "Europe/London", "2026-11-10", utc(2026, 11, 10, 0, 0)),
    ],
)
def test_date_only_values_keep_stated_date(raw, zone, local_date, expected_utc):
    parsed = parse_datetime(raw, zone)
    assert parsed is not None
    assert parsed.precision == "date"
    assert parsed.local_iso == local_date
    assert parsed.utc == expected_utc


@pytest.mark.parametrize("raw", ["", None, "not a date", "Sat, 30 Dec 1899 15:00:00 GMT", "0001-01-01T00:00:00Z"])
def test_unparseable_or_bogus_dates_are_rejected(raw):
    assert parse_datetime(raw, "UTC") is None


def test_event_time_uses_stated_date_for_date_precision():
    parsed = parse_datetime("Wed, 11 Nov 2026 00:00:00 +0800", "Asia/Hong_Kong")
    # карточка должна попасть в 11 ноября, хотя момент в UTC — ещё 10-е
    assert event_time(parsed, utc(2030, 1, 1)) == utc(2026, 11, 11)
    timed = parse_datetime("Mon, 9 Nov 2026 21:00:00 GMT", "UTC")
    assert event_time(timed, utc(2030, 1, 1)) == utc(2026, 11, 9, 21, 0)
    assert event_time(None, utc(2026, 11, 12, 8, 0)) == utc(2026, 11, 12, 8, 0)


def test_extract_mentioned_date():
    text = ("Speech by Mr Christopher J Waller, Member of the Board of Governors of the Federal Reserve "
            "System, at the Economic Club, Washington DC, 10 November 2026.")
    assert extract_mentioned_date(text) == date(2026, 11, 10)
    assert extract_mentioned_date("Remarks delivered on November 3rd, 2026 in London") == date(2026, 11, 3)
    assert extract_mentioned_date("No date here") is None
    assert extract_mentioned_date("31 February 2026") is None


def test_date_from_url():
    parsed = date_from_url("https://www.federalreserve.gov/newsevents/testimony/powell20260714a.htm", "America/New_York")
    assert parsed is not None
    assert parsed.local_iso == "2026-07-14"
    assert parsed.precision == "date"
    assert parsed.basis == "inferred_from_url"
    assert date_from_url("https://www.boj.or.jp/en/statistics/boj/other/acmai/release/2026/ac261010.htm") is None
    assert date_from_url(None) is None
    future = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y%m%d")
    assert date_from_url(f"https://example.org/doc{future}.htm") is None


def test_iso_utc():
    assert iso_utc(datetime(2026, 11, 10, 17, 45, tzinfo=timezone(timedelta(hours=1)))) == "2026-11-10T16:45:00Z"
    assert iso_utc(None) is None
