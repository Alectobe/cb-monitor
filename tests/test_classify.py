import pytest
import yaml

from cbmonitor.classify import Taxonomy, compile_term
from cbmonitor.config import BASE_DIR
from cbmonitor.registry import load_registry


@pytest.fixture(scope="module")
def tax():
    return Taxonomy.load(BASE_DIR / "config" / "taxonomy.yaml")


def codes(result):
    return [t["code"] for t in result["topics"]]


def reason_codes(result):
    return [r["code"] for r in result["priority"]["reasons"]]


# ----------------------------------------------------------------------------- синтаксис терминов


def test_term_wildcard_and_word_boundaries():
    term = compile_term("regulat*")
    assert term.find("New Regulation issued", "new regulation issued")
    assert term.find("regulatory changes", "regulatory changes")
    assert not term.find("deregulated", "deregulated")  # граница слова слева


def test_term_space_matches_hyphen():
    term = compile_term("cross border payment*")
    for text in ("Cross-border payments roadmap", "cross border payment systems"):
        assert term.find(text, text.lower())


def test_uppercase_acronym_is_case_sensitive():
    swift = compile_term("SWIFT")
    assert swift.find("Access to SWIFT restricted", "access to swift restricted")
    assert not swift.find("a swift response", "a swift response")
    ai = compile_term("AI")
    assert not ai.find("Guida ai servizi di pagamento", "guida ai servizi di pagamento")


def test_cjk_term_matches_as_substring():
    term = compile_term("金融政策")
    text = "当面の金融政策運営について"
    hits = term.find(text, text.lower())
    assert hits and text[hits[0][0]:hits[0][1]] == "金融政策"


# ----------------------------------------------------------------------------- классификация


def test_fomc_statement_is_high_priority_decision(tax):
    r = tax.classify(
        "Federal Reserve issues FOMC statement", "",
        "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm",
        source_doc_type_default="press_release", topic_hints={"monetary_policy": 2}, institution_weight=3,
    )
    assert r["doc_type"]["code"] == "policy_decision"
    assert r["doc_type"]["basis"]["kind"] == "title"
    assert "monetary_policy" in codes(r)
    assert r["priority"]["level"] == "high"
    assert r["taxonomy_version"] == tax.version


def test_rate_change_headline_without_the_word_decision(tax):
    r = tax.classify("Policy rate raised to 2 per cent", "", "https://www.riksbank.se/en-gb/press-and-published/notices-and-press-releases/press-releases/2026/policy-rate-raised/",
                     source_doc_type_default="press_release", institution_weight=2)
    assert r["doc_type"]["code"] == "policy_decision"
    assert "rule:rate_change" in reason_codes(r)
    assert r["priority"]["level"] == "high"


def test_active_voice_rate_headline_is_a_decision(tax):
    # заголовок пресс-релиза ЦБ Чехии: глагол в действительном залоге и «interest rates» без уточнения
    r = tax.classify("CNB increases interest rates",
                     "At its meeting today, the CNB Bank Board increased the two-week repo rate by 0.25 percentage point to 4.00%.",
                     "http://www.cnb.cz/en/cnb-news/press-releases/CNB-increases-interest-rates-00025/",
                     source_doc_type_default="press_release", institution_weight=1)
    assert r["doc_type"]["code"] == "policy_decision" and "monetary_policy" in codes(r)
    assert "rule:rate_change" in reason_codes(r) and r["priority"]["level"] == "high"


@pytest.mark.parametrize(("title", "url"), [
    ("Central Bank keeps interest rate corridor parameters unchanged", "https://www.cbar.az/press-release-5585/x"),
    ("Base rate lowered to 15.75%", "https://nationalbank.kz/en/news/press-relizy/20503"),
])
def test_decision_about_a_locally_named_rate_gets_the_monetary_policy_topic(tax, title, url):
    r = tax.classify(title, "", url, source_doc_type_default="press_release", institution_weight=1)
    assert r["doc_type"]["code"] == "policy_decision" and "monetary_policy" in codes(r)
    assert r["priority"]["level"] == "high"


def test_vacancy_rates_are_not_a_job_advert(tax):
    r = tax.classify("High vacancy rates and narrowing yield spreads hamper recovery on the CRE market", "",
                     "https://www.mnb.hu/en/pressroom/press-releases/press-releases-2026/high-vacancy-rates",
                     source_doc_type_default="press_release")
    assert r["doc_type"]["code"] == "press_release"
    assert "rule:routine" not in reason_codes(r) and "governance_org" not in codes(r)
    advert = tax.classify("Vacancy notice: Senior Economist", "", "https://example.org/careers/1")
    assert advert["doc_type"]["code"] == "announcement" and "rule:routine" in reason_codes(advert)


# Русскоязычные сообщения (нацбанк Киргизии публикует часть новостей только по-русски)


def test_russian_supervisory_notice_is_enforcement(tax):
    title = "За нарушение требований законодательства Кыргызской Республики и нормативных правовых актов Национального..."
    text = ("За нарушение требований законодательства Кыргызской Республики и нормативных правовых актов Национального банка "
            "с 11 ноября по 25 ноября 2026 года включительно приостановлено действие лицензии обменного бюро.")
    r = tax.classify(title, text, "https://www.nbkr.kg/newsout.jsp?item=31&lang=RUS&material=135045",
                     source_doc_type_default="press_release", institution_weight=1)
    assert r["doc_type"]["code"] == "enforcement" and r["doc_type"]["basis"]["kind"] == "title"
    assert "banking_regulation" in codes(r) and r["priority"]["level"] == "medium"
    fine = tax.classify(title, "В отношении одного обменного бюро наложен штраф в размере 55 000 сомов.",
                        "https://www.nbkr.kg/newsout.jsp?item=31&lang=RUS&material=135018", source_doc_type_default="press_release")
    assert fine["doc_type"]["code"] == "enforcement" and "banking_regulation" in codes(fine)


def test_russian_fines_are_not_the_sanctions_agenda(tax):
    fine = tax.classify("Информация о мерах воздействия",
                        "К банку применены штрафные санкции за нарушение экономических нормативов.", "https://example.kg/1")
    assert fine["doc_type"]["code"] == "enforcement" and "banking_regulation" in codes(fine)
    assert "rule:sanctions" not in reason_codes(fine) and "aml_sanctions" not in codes(fine)
    regime = tax.classify("О соблюдении санкционного режима",
                          "Банкам направлены разъяснения о международных санкциях в отношении отдельных лиц.", "https://example.kg/2")
    assert "rule:sanctions" in reason_codes(regime) and "aml_sanctions" in codes(regime)


def test_russian_imf_mission_and_policy_rate(tax):
    imf = tax.classify("В Кыргызской Республике начала работу миссия Международного валютного фонда", "",
                       "https://www.nbkr.kg/newsout.jsp?item=31&lang=RUS&material=135015", source_doc_type_default="press_release")
    assert "international_cooperation" in codes(imf)
    rate = tax.classify("Национальный банк сохранил размер учетной ставки на уровне 11 процентов", "",
                        "https://www.nbkr.kg/newsout.jsp?item=31&lang=RUS&material=1", source_doc_type_default="press_release")
    assert rate["doc_type"]["code"] == "policy_decision" and "monetary_policy" in codes(rate)


def test_routine_tender_result_is_low(tax):
    r = tax.classify("Exchange Fund Bills Tender Results", "", "https://www.hkma.gov.hk/eng/news-and-media/press-releases/2026/11/20261111-3/",
                     source_doc_type_default="press_release", institution_weight=2)
    assert r["doc_type"]["code"] == "market_operation"
    assert "rule:routine" in reason_codes(r)
    assert r["priority"]["level"] == "low"
    assert r["priority"]["score"] == 0


def test_russia_mention_raises_priority_and_is_explained(tax):
    title = "Statement on the extension of sanctions against Russia"
    text = "The restrictive measures concern assets of the Russian Federation held in the Union."
    r = tax.classify(title, text, "https://example.org/pr", source_doc_type_default="press_release", institution_weight=1)
    assert "russia_related" in codes(r)
    assert "aml_sanctions" in codes(r)
    reasons = {x["code"]: x for x in r["priority"]["reasons"]}
    assert "rule:russia" in reasons
    hit = reasons["rule:russia"]
    source = title if hit["field"] == "title" else text
    assert source[hit["start"]:hit["end"]].lower().startswith("russia")
    assert r["priority"]["level"] == "high"


def test_match_positions_point_at_the_matched_words(tax):
    title = "Financial Stability Report: systemic risk remains elevated"
    text = "The macroprudential stance is unchanged; stress tests show adequate capital."
    r = tax.classify(title, text, "https://example.org/fsr", institution_weight=3)
    topic = next(t for t in r["topics"] if t["code"] == "financial_stability")
    assert topic["matches"]
    for m in topic["matches"]:
        source = title if m["field"] == "title" else text
        fragment = source[m["start"]:m["end"]]
        assert fragment, m
        assert fragment.lower()[:4] == m["term"].lower().rstrip("*")[:4]
    assert "rule:flagship_report" in reason_codes(r)
    assert r["doc_type"]["code"] == "report"


def test_speech_section_of_site_beats_title_keywords(tax):
    r = tax.classify("Monetary policy decisions under uncertainty − speech by Jane Doe", "",
                     "https://www.bankofengland.co.uk/speech/2026/november/jane-doe-speech")
    assert r["doc_type"]["code"] == "speech"
    assert r["doc_type"]["basis"]["kind"] == "url"


def test_source_declared_doc_type_wins(tax):
    r = tax.classify("Minutes and reports of the quarter", "", "https://example.org/x", source_doc_type="speech")
    assert r["doc_type"] == {"code": "speech", "basis": {"kind": "source"}}


def test_fallback_doc_types(tax):
    assert tax.classify("Something else", "", "https://example.org/x", source_doc_type_default="press_release")["doc_type"] == {
        "code": "press_release", "basis": {"kind": "source_default"}}
    assert tax.classify("Something else", "", "https://example.org/x")["doc_type"]["code"] == "other"


def test_italian_preposition_is_not_artificial_intelligence(tax):
    r = tax.classify("Guida ai servizi", "Informazioni ai cittadini", "https://www.bancaditalia.it/x")
    assert "fintech_ai" not in codes(r)
    r2 = tax.classify("Generative AI in banking supervision", "", "https://example.org/x")
    assert "fintech_ai" in codes(r2)


def test_single_mention_in_long_text_is_not_enough(tax):
    filler = "The governor thanked the organisers and spoke about the history of the institution. " * 9
    one = tax.classify("Opening remarks", filler + "He also mentioned climate.", "https://example.org/x")
    assert "climate_esg" not in codes(one)
    two = tax.classify("Opening remarks", filler + "He discussed climate and green finance and net zero.", "https://example.org/x")
    assert "climate_esg" in codes(two)


def test_source_topic_hint_assigns_topic_with_basis(tax):
    r = tax.classify("Guide to licence applications", "", "https://www.bankingsupervision.europa.eu/x",
                     topic_hints={"banking_regulation": 2})
    topic = next(t for t in r["topics"] if t["code"] == "banking_regulation")
    assert topic["hint"] == 2


def test_research_paper_is_not_high_priority(tax):
    r = tax.classify(
        "ECB perception of non-banks: a machine learning-based approach",
        "We study systemic risk and financial stability implications of non-bank financial intermediation and capital requirements.",
        "https://www.ecb.europa.eu/pub/pdf/scpwps/ecb.wp3100.en.pdf", source_doc_type_default="report", institution_weight=3,
    )
    assert r["doc_type"]["code"] == "research"
    assert r["priority"]["level"] != "high"


def test_section_labels_and_administrative_penalties_do_not_trigger_alarms(tax):
    # реальные случаи из лент Банка Италии и ЦБ Ирландии
    label = tax.classify("Guide", "Attuazione della politica monetaria ed Emergency Liquidity Assistance",
                         "https://www.bancaditalia.it/compiti/polmon-garanzie/guide/index.html", institution_weight=2)
    assert "rule:emergency" not in reason_codes(label)
    fine = tax.classify(
        "The Central Bank takes action against Alan Dalton for breaches of Market Abuse Regulation",
        "The Central Bank has fined Alan Dalton. Central Bank of Ireland imposed sanctions on Mr. Alan Dalton in the total amount of €67,580.",
        "https://www.centralbank.ie/news/article/press-release-x", source_doc_type_default="press_release", institution_weight=1)
    assert fine["doc_type"]["code"] == "enforcement"
    assert "rule:sanctions" not in reason_codes(fine) and fine["priority"]["level"] != "high"
    # настоящие поводы по-прежнему срабатывают
    real = tax.classify("Bank cuts policy rate at emergency meeting", "", "https://example.org/x", institution_weight=2)
    assert "rule:emergency" in reason_codes(real) and real["priority"]["level"] == "high"


def test_japanese_titles_are_classified(tax):
    r = tax.classify("金融安定理事会による「G20金融規制改革の実施モニタリングレビュー：2026年報告書」の公表について", "",
                     "https://www.boj.or.jp/intl_finance/meeting/fsb/fsb261105.htm", institution_weight=3)
    assert r["doc_type"]["code"] == "report"
    assert {"financial_stability", "banking_regulation"} <= set(codes(r))


def test_at_most_four_topics_sorted_by_score(tax):
    text = ("Inflation, monetary policy, financial stability, stablecoins, CBDC, climate risk, cyber risk, "
            "payment systems, Basel III capital requirements and anti-money laundering.")
    r = tax.classify("Annual overview", text, "https://example.org/x")
    assert len(r["topics"]) == tax.max_topics == 4
    scores = [t["score"] for t in r["topics"]]
    assert scores == sorted(scores, reverse=True)


# ----------------------------------------------------------------------------- согласованность конфигурации


def test_registry_refers_only_to_known_taxonomy_codes(tax):
    registry = load_registry(BASE_DIR / "config" / "sources.yaml")
    for inst in registry["institutions"]:
        for src in inst["sources"]:
            for field in ("doc_type", "doc_type_default"):
                if src.get(field):
                    assert src[field] in tax.doc_types, f"{src['key']}: {field}={src[field]}"
            for code in (src.get("topic_hints") or {}):
                assert code in tax.topics, f"{src['key']}: topic_hints {code}"


def test_taxonomy_codes_are_unique():
    data = yaml.safe_load((BASE_DIR / "config" / "taxonomy.yaml").read_text(encoding="utf-8"))
    for section in ("topics", "doc_types"):
        seen = [x["code"] for x in data[section]]
        assert len(seen) == len(set(seen)), section
    for topic in data["topics"]:
        terms = [str(t) for t in topic.get("strong", []) + topic.get("weak", [])]
        assert all(isinstance(t, str) and t.strip() for t in terms), topic["code"]
