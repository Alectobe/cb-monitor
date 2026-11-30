"""ИИ-аннотации проверяются на подставном клиенте: к настоящему API тесты не обращаются."""
import dataclasses
import json
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from cbmonitor import db as database
from cbmonitor.collector import Collector
from cbmonitor.llm import (
    FALLBACK_BETA,
    PROMPT_VERSION,
    Annotator,
    AnnotatorBusy,
    AnnotatorUnavailable,
    verify_quote,
)
from cbmonitor.models import Event, Item

from .conftest import ALL_FEEDS, BOJ_EN, FRB_ALL, hours_ago

TITLE = "Federal Reserve issues FOMC statement"
EXCERPT = ("The Committee decided to maintain the target range for the federal funds rate at 3-1/2 to 3-3/4 percent. "
           "Inflation remains somewhat elevated.")
GOOD = {"title_ru": "ФРС опубликовала заявление FOMC",
        "summary_ru": "Комитет сохранил целевой диапазон ставки по федеральным фондам на уровне 3,5–3,75%.",
        "evidence_quote": "decided to maintain the target range for the federal funds rate"}


def reply(payload, stop_reason="end_turn", model="claude-opus-5-5"):
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return SimpleNamespace(stop_reason=stop_reason, model=model, content=[
        SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)])


class FakeClient:
    """Записывает запросы и отдаёт заготовленные ответы; .messages и .beta.messages различаются по пути."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[tuple[str, dict]] = []
        self.messages = SimpleNamespace(create=lambda **kw: self._create("messages", kw))
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: self._create("beta", kw)))

    def _create(self, path, kwargs):
        self.calls.append((path, kwargs))
        response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(response, Exception):
            raise response
        return response


def annotate(annotator, title=TITLE, excerpt=EXCERPT):
    return annotator.annotate(title=title, excerpt=excerpt, institution="Federal Reserve Board", language="en")


def test_request_follows_current_api_shape():
    client = FakeClient(reply(GOOD))
    result = annotate(Annotator("claude-opus-5-5", client))
    path, request = client.calls[0]
    assert path == "beta" and request["betas"] == [FALLBACK_BETA] and request["fallbacks"] == "default"
    assert request["model"] == "claude-opus-5-5" and request["max_tokens"] == 16000
    assert request["output_config"]["effort"] == "low"
    schema = request["output_config"]["format"]
    assert schema["type"] == "json_schema" and schema["schema"]["additionalProperties"] is False
    assert set(schema["schema"]["required"]) == {"title_ru", "summary_ru", "evidence_quote"}
    # параметры, которые текущие модели отклоняют, не отправляются
    assert not {"thinking", "temperature", "top_p", "top_k", "tool_choice"} & request.keys()
    assert request["system"][0]["cache_control"] == {"type": "ephemeral"}
    message = request["messages"][0]["content"]
    assert TITLE in message and EXCERPT in message and "Federal Reserve Board" in message
    assert result["status"] == "ok" and result["prompt_version"] == PROMPT_VERSION and len(result["input_sha256"]) == 64


def test_models_without_server_side_fallback_use_plain_endpoint():
    client = FakeClient(reply(GOOD, model="claude-haiku-5-5"))
    annotate(Annotator("claude-haiku-5-5", client))
    path, request = client.calls[0]
    assert path == "messages" and "fallbacks" not in request and "betas" not in request
    disabled = FakeClient(reply(GOOD))
    annotate(Annotator("claude-opus-5-5", disabled, use_fallbacks=False))
    assert disabled.calls[0][0] == "messages"


def test_quote_is_checked_against_stored_text():
    ok = annotate(Annotator("claude-opus-5-5", FakeClient(reply(GOOD))))
    assert ok["quote_verified"] is True and ok["evidence_quote"] == GOOD["evidence_quote"]
    assert ok["title_ru"] == GOOD["title_ru"] and ok["model"] == "claude-opus-5-5"

    invented = {**GOOD, "evidence_quote": "the Committee decided to cut the rate by 50 basis points"}
    bad = annotate(Annotator("claude-opus-5-5", FakeClient(reply(invented))))
    assert bad["status"] == "ok" and bad["quote_verified"] is False and bad["evidence_quote"] == ""

    title_only = annotate(Annotator("claude-opus-5-5", FakeClient(reply({**GOOD, "summary_ru": "", "evidence_quote": ""}))), excerpt="")
    assert title_only["status"] == "ok" and title_only["summary_ru"] == "" and title_only["quote_verified"] is True


def test_verify_quote_normalizes_case_and_whitespace_only():
    assert verify_quote("FEDERAL   funds\nrate at 3-1/2", TITLE, EXCERPT)
    assert verify_quote("FOMC statement", TITLE, "")
    assert not verify_quote("rate", TITLE, EXCERPT)  # слишком коротко, чтобы что-то подтверждать
    assert not verify_quote("federal funds rate at 4 percent", TITLE, EXCERPT)
    assert not verify_quote("", TITLE, EXCERPT)


@pytest.mark.parametrize(("response", "status"), [
    (reply(GOOD, stop_reason="refusal"), "refused"),
    (reply(GOOD, stop_reason="max_tokens"), "failed"),
    (reply("not json at all"), "failed"),
    (reply({"title_ru": "", "summary_ru": "x", "evidence_quote": "y"}), "failed"),
    (reply({"summary_ru": "нет заголовка"}), "failed"),
])
def test_unusable_responses_are_recorded_not_raised(response, status):
    result = annotate(Annotator("claude-opus-5-5", FakeClient(response)))
    assert result["status"] == status and result["error"] and "title_ru" not in result


def _sdk_error(cls, status):
    import anthropic
    import httpx2

    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    if cls is anthropic.APIConnectionError:
        return cls(request=request)
    return cls("error", response=httpx2.Response(status, request=request), body=None)


def test_sdk_errors_are_split_into_retry_stop_and_record():
    anthropic = pytest.importorskip("anthropic")
    for cls, status in ((anthropic.RateLimitError, 429), (anthropic.InternalServerError, 500), (anthropic.APIConnectionError, 0)):
        with pytest.raises(AnnotatorBusy):
            annotate(Annotator("claude-opus-5-5", FakeClient(_sdk_error(cls, status))))
    for cls, status in ((anthropic.AuthenticationError, 401), (anthropic.PermissionDeniedError, 403), (anthropic.NotFoundError, 404)):
        with pytest.raises(AnnotatorUnavailable):
            annotate(Annotator("claude-opus-5-5", FakeClient(_sdk_error(cls, status))))
    rejected = annotate(Annotator("claude-opus-5-5", FakeClient(_sdk_error(anthropic.BadRequestError, 400))))
    assert rejected["status"] == "failed" and "400" in rejected["error"]
    # без ключа SDK бросает TypeError при запросе: это отключение аннотаций с причиной, а не сбой в журнале
    no_key = TypeError('"Could not resolve authentication method. Expected one of api_key, auth_token, or credentials"')
    with pytest.raises(AnnotatorUnavailable, match="учётные данные"):
        annotate(Annotator("claude-opus-5-5", FakeClient(no_key)))
    with pytest.raises(TypeError):  # прочие TypeError — ошибки программы, их не маскируем
        annotate(Annotator("claude-opus-5-5", FakeClient(TypeError("unexpected keyword argument"))))


# ----------------------------------------------------------------------------- в составе сбора


@pytest.fixture()
def llm_collector(app_db, routes):
    for url in ALL_FEEDS:
        routes.feed(url, [])
    routes.feed(FRB_ALL, [{"title": TITLE, "link": "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm",
                           "description": EXCERPT, "pubDate": hours_ago(5)}])
    routes.feed(BOJ_EN, [{"title": "Money Stock (Oct.)", "link": "https://www.boj.or.jp/en/statistics/money/ms/ms2610.pdf",
                          "pubDate": hours_ago(9)}])
    settings = dataclasses.replace(app_db, llm_provider="anthropic", llm_min_priority="medium")

    def make(*responses):
        client = FakeClient(*responses)
        collector = Collector(settings, transport=httpx.MockTransport(routes), annotator=Annotator("claude-opus-5-5", client))
        return collector, client

    return make


def test_annotations_are_added_without_touching_classification_or_review(llm_collector):
    collector, client = llm_collector(reply(GOOD))
    summary = collector.run_once(force=True, pages=False)
    collector.fetcher.close()
    assert summary["annotated"] == 1 and len(client.calls) == 1  # низкий приоритет не аннотируется
    with database.read_session() as db:
        fomc = db.scalars(select(Item).where(Item.title == TITLE)).one()
        money = db.scalars(select(Item).where(Item.title == "Money Stock (Oct.)")).one()
        assert fomc.annotation["status"] == "ok" and fomc.annotation["title_ru"] == GOOD["title_ru"]
        assert money.annotation is None
        event = db.get(Event, fomc.event_id)
        assert event.title == TITLE  # заголовок карточки остаётся оригинальным
        assert event.doc_type == "policy_decision" and event.priority == "high" and event.priority_origin == "auto"
        assert event.review_status == "new" and {t.origin for t in event.topics} == {"auto"}
        assert "заявление fomc" in event.search_text  # по переводу работает поиск
    assert collector.annotate() == 0 and len(client.calls) == 1  # повторно не запрашивается


def test_failed_annotation_is_not_retried_and_outages_stop_the_pass(llm_collector):
    collector, client = llm_collector(reply(GOOD, stop_reason="refusal"))
    assert collector.run_once(force=True, pages=False)["annotated"] == 0
    with database.read_session() as db:
        assert db.scalars(select(Item).where(Item.title == TITLE)).one().annotation["status"] == "refused"
    assert collector.annotate() == 0 and len(client.calls) == 1
    collector.fetcher.close()


def test_missing_credentials_disable_annotations_but_not_collection(llm_collector):
    collector, client = llm_collector(_sdk_error(pytest.importorskip("anthropic").AuthenticationError, 401))
    summary = collector.run_once(force=True, pages=False)
    assert summary["items_new"] == 2 and summary["annotated"] == 0 and summary["error"] == 0
    assert collector.llm_disabled and "AuthenticationError" in collector.llm_disabled
    assert collector.annotate() == 0 and len(client.calls) == 1  # до перезапуска запросов больше нет
    collector.fetcher.close()
