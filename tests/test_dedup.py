from datetime import date, datetime, timedelta, timezone

from cbmonitor.dedup import (
    Probe,
    containment,
    content_hash,
    jaccard,
    numeric_tokens,
    rule_aggregator,
    rule_lang_variant,
    rule_same_institution,
    rule_same_url,
    rule_simultaneous_translation,
    title_key,
    title_tokens,
)

T0 = datetime(2026, 11, 10, 14, 0, tzinfo=timezone.utc)


def probe(title="", *, inst=1, agg=False, url="x.org/a", lang_key=None, language="en", summary="",
          published=T0, local=None, seen=None, pid=1, precise=False) -> Probe:
    return Probe(
        id=pid, event_id=pid, institution_id=inst, aggregator=agg, url_key=url,
        url_lang_key=lang_key if lang_key is not None else url, language=language,
        tokens=frozenset(title_key(title).split()), summary=summary,
        content_hash=content_hash(title, summary), published_at=published,
        local_date=local or (published.date() if published else None), first_seen_at=seen or T0,
        precise=precise, truncated=title.rstrip().endswith(("...", "…")),
    )


# ----------------------------------------------------------------------------- отпечатки


def test_title_tokens_drop_noise_but_keep_numbers():
    assert title_tokens("Waller, The Case for Cutting Now") == ["waller", "case", "cutting", "now"]
    assert set(title_tokens("Principals and Agents − speech by Jonathan Hall")) == {"principals", "agents", "jonathan", "hall"}
    assert "7" in title_tokens("Results of 7-year HKD Bonds Tender")
    assert numeric_tokens(title_tokens("PS20/26 – Amendments 2026")) == frozenset({"ps20", "26", "2026"})


def test_title_key_ignores_order_case_and_punctuation():
    assert title_key("Monetary Policy Report – November 2026") == title_key("november 2026: monetary policy report")


def test_content_hash_ignores_case_and_whitespace():
    assert content_hash("FOMC  Statement", "Text\n here") == content_hash("fomc statement", "text here")
    assert content_hash("A", "one") != content_hash("A", "two")


def test_set_measures():
    a, b = frozenset("abcd"), frozenset("abc")
    assert jaccard(a, b) == 0.75
    assert containment(a, b) == 1.0
    assert jaccard(a, frozenset()) == 0.0


# ----------------------------------------------------------------------------- R1: та же ссылка


def test_same_url_same_title_is_duplicate():
    a = probe("Federal Reserve issues FOMC statement", url="federalreserve.gov/pr/monetary20261028a.htm")
    b = probe("Federal Reserve issues FOMC statement", url="federalreserve.gov/pr/monetary20261028a.htm", pid=2)
    assert rule_same_url(a, b)[0] == "url"


def test_shared_placeholder_link_with_different_titles_is_not_duplicate():
    a = probe("Auction of State Government Securities", url="rbi.org.in/Scripts/BS_PressReleaseDisplay.aspx")
    b = probe("Money Market Operations as on November 10", url="rbi.org.in/Scripts/BS_PressReleaseDisplay.aspx", pid=2)
    assert rule_same_url(a, b) is None


# ----------------------------------------------------------------------------- R2: языковые версии


def test_language_variant_same_institution():
    en = probe("Money Stock (Oct.)", url="boj.or.jp/en/statistics/ms2610.pdf", lang_key="boj.or.jp/statistics/ms2610.pdf")
    ja = probe("マネーストック（10月）", url="boj.or.jp/statistics/ms2610.pdf", lang_key="boj.or.jp/statistics/ms2610.pdf",
               language="ja", pid=2)
    verdict = rule_lang_variant(ja, en)
    assert verdict and verdict[0] == "lang_variant"


def test_language_variant_requires_other_language_institution_and_close_dates():
    en = probe("Money Stock", url="boj.or.jp/en/a.pdf", lang_key="boj.or.jp/a.pdf")
    assert rule_lang_variant(probe("Money Stock", url="boj.or.jp/a.pdf", lang_key="boj.or.jp/a.pdf", pid=2), en) is None
    other_inst = probe("x", url="boj.or.jp/a.pdf", lang_key="boj.or.jp/a.pdf", language="ja", inst=2, pid=2)
    assert rule_lang_variant(other_inst, en) is None
    late = probe("x", url="boj.or.jp/a.pdf", lang_key="boj.or.jp/a.pdf", language="ja", pid=2,
                 published=T0 + timedelta(days=10))
    assert rule_lang_variant(late, en) is None


EN_FSR = "Bundesbank: Risks to financial stability remain elevated | The 2026 Financial Stability Review sees challenges"
DE_FSR = "Bundesbank: Risiken für die Finanzstabilität bleiben erhöht | Finanzstabilitätsbericht 2026 sieht Herausforderungen"


def test_simultaneous_translation_at_another_address():
    en = probe(EN_FSR, url="bundesbank.de/en/press/risks-1014714", language="en", precise=True)
    de = probe(DE_FSR, url="bundesbank.de/de/presse/risiken-1014712", language="de", precise=True, pid=2)
    verdict = rule_simultaneous_translation(de, en)
    assert verdict[0] == "lang_variant" and verdict[1] < 1.0
    assert "2026" in verdict[2] and "bundesbank" in verdict[2]


def test_simultaneous_translation_is_conservative():
    en = probe(EN_FSR, language="en", precise=True)

    def de(title=DE_FSR, **kw):
        return probe(title, url="bundesbank.de/de/x", pid=2, **{"language": "de", "precise": True, **kw})

    assert rule_simultaneous_translation(de(language="en"), en) is None                      # тот же язык
    assert rule_simultaneous_translation(de(published=T0 + timedelta(minutes=5)), en) is None  # не одновременно
    assert rule_simultaneous_translation(de(precise=False), en) is None                      # известна только дата
    assert rule_simultaneous_translation(de(inst=2), en) is None                             # другой институт
    assert rule_simultaneous_translation(de(DE_FSR.replace("2026", "2025")), en) is None     # другие числа
    assert rule_simultaneous_translation(de("Bundesbank: Zahlungsverkehr und Bargeld"), en) is None  # одно общее слово
    # реальный случай из ленты Банка Италии: общее только «KB» из подписи к файлу
    it = probe('Titoli "IT" [csv, 5.8 KB]', language="it", precise=True, pid=2)
    ecb = probe("Consolidated financial statement of the Eurosystem [pdf, 253.3 KB]", language="en", precise=True)
    assert rule_simultaneous_translation(it, ecb) is None


# ----------------------------------------------------------------------------- R3/R4: тот же институт


def test_same_title_same_day_other_url_is_near_duplicate():
    a = probe("Monetary Policy Report – November 2026", url="boe/a")
    b = probe("Monetary Policy Report - November 2026", url="boe/b", pid=2)
    verdict = rule_same_institution(a, b)
    assert verdict and verdict[0] in ("near_dup", "content")


def test_identical_text_is_reported_as_content_match():
    a = probe("Monetary Policy Report November 2026", url="boe/a", summary="The Committee voted to hold rates.")
    b = probe("Monetary Policy Report November 2026", url="boe/b", summary="The Committee voted to hold rates.", pid=2)
    assert rule_same_institution(a, b)[0] == "content"


def test_different_numbers_block_merge():
    a = probe("Results of 7-year HKD HKSAR Institutional Government Bonds Tender", url="hk/a")
    b = probe("Results of 3-year HKD HKSAR Institutional Government Bonds Tender", url="hk/b", pid=2)
    assert rule_same_institution(a, b) is None


def test_recurring_title_on_consecutive_days_is_not_merged():
    day1 = datetime(2026, 11, 9, 16, 0, tzinfo=timezone.utc)   # полночь 10.11 по Гонконгу
    day2 = datetime(2026, 11, 10, 16, 0, tzinfo=timezone.utc)  # полночь 11.11 по Гонконгу
    a = probe("Exchange Fund Bills Tender Results", url="hk/a", published=day1, local=date(2026, 11, 10))
    b = probe("Exchange Fund Bills Tender Results", url="hk/b", published=day2, local=date(2026, 11, 11), pid=2)
    assert rule_same_institution(b, a) is None


def test_generic_short_title_needs_identical_text():
    a = probe("Press release", url="x/a")
    b = probe("Press release", url="x/b", pid=2)
    assert rule_same_institution(a, b) is None
    text = "The Bank announces the publication of its quarterly report on payment systems."
    assert rule_same_institution(probe("Press release", url="x/a", summary=text),
                                 probe("Press release", url="x/b", summary=text, pid=2))[0] == "content"


def test_truncated_titles_are_not_merged_by_their_visible_beginning():
    # нацбанк Киргизии: вместо заголовка — обрезанное начало текста, у разных сообщений оно одинаковое
    teaser = "За нарушение требований законодательства Кыргызской Республики и нормативных правовых актов Национального..."
    assert rule_same_institution(probe(teaser, url="nbkr/1"), probe(teaser, url="nbkr/2", pid=2)) is None
    ellipsis = teaser[:-3] + "…"
    assert rule_same_institution(probe(ellipsis, url="nbkr/1"), probe(teaser, url="nbkr/2", pid=2)) is None
    # совпавший текст остаётся доказательством того, что публикация одна
    text = "Национальный банк применил меры воздействия к банку за нарушение экономических нормативов."
    assert rule_same_institution(probe(teaser, url="nbkr/1", summary=text),
                                 probe(teaser, url="nbkr/2", summary=text, pid=2))[0] == "content"
    # полный заголовок с тем же текстом ведёт себя по-прежнему
    full = teaser[:-3] + " банка"
    assert rule_same_institution(probe(full, url="nbkr/1"), probe(full, url="nbkr/2", pid=2)) is not None


def test_same_title_but_clearly_different_texts_is_not_merged():
    s1 = "The Board approved the application of First National Bank to acquire Second Regional Bancorp in Ohio."
    s2 = "Governor Smith will deliver opening remarks at the annual community development research seminar."
    a = probe("Federal Reserve Board announces approval of application", url="frb/a", summary=s1)
    b = probe("Federal Reserve Board announces approval of application", url="frb/b", summary=s2, pid=2)
    assert rule_same_institution(a, b) is None


def test_other_institution_is_never_a_same_institution_duplicate():
    a = probe("Monetary Policy Report November 2026", inst=1)
    b = probe("Monetary Policy Report November 2026", inst=2, pid=2)
    assert rule_same_institution(a, b) is None


# ----------------------------------------------------------------------------- R5: агрегатор


def test_aggregator_copy_matches_primary_speech():
    fed = probe("Waller, The Case for Cutting Now", inst=1, published=T0, local=date(2026, 11, 10))
    bis = probe("Christopher J Waller: The case for cutting now", inst=9, agg=True,
                published=T0 + timedelta(days=4), pid=2)
    verdict = rule_aggregator(bis, fed, mentioned=frozenset({1}), event_date=date(2026, 11, 10))
    assert verdict and verdict[0] == "aggregator"
    assert "дата события 2026-11-10" in verdict[2]


def test_aggregator_rejects_other_institution_or_other_date():
    fed = probe("Waller, The Case for Cutting Now", inst=1, local=date(2026, 11, 10))
    bis = probe("Christopher J Waller: The case for cutting now", inst=9, agg=True, pid=2)
    assert rule_aggregator(bis, fed, mentioned=frozenset({5}), event_date=date(2026, 11, 10)) is None
    assert rule_aggregator(bis, fed, mentioned=frozenset({1}), event_date=date(2026, 10, 1)) is None


def test_aggregator_without_context_needs_near_identical_long_title():
    prim = probe("Opening remarks at the conference", inst=1)
    agg = probe("Jane Doe: Opening remarks at the conference", inst=9, agg=True, pid=2,
                published=T0 + timedelta(days=3))
    # нет ни даты события, ни названного института → короткий общий заголовок не склеиваем
    assert rule_aggregator(agg, prim, mentioned=frozenset(), event_date=None) is None
    prim2 = probe("Integrated, open and resilient: Europe's strengths in a fragmenting world", inst=1)
    agg2 = probe("Integrated, open and resilient - Europe's strengths in a fragmenting world", inst=9, agg=True,
                 pid=2, published=T0 + timedelta(days=3))
    assert rule_aggregator(agg2, prim2, mentioned=frozenset(), event_date=None)[0] == "aggregator"


def test_aggregator_window_without_event_date():
    prim = probe("Integrated, open and resilient: Europe's strengths in a fragmenting world", inst=1)
    too_late = probe("Integrated, open and resilient - Europe's strengths in a fragmenting world", inst=9, agg=True,
                     pid=2, published=T0 + timedelta(days=60))
    assert rule_aggregator(too_late, prim, mentioned=frozenset(), event_date=None) is None
