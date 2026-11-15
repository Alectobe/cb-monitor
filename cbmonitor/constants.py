"""Справочники кодов и их русских подписей."""
from __future__ import annotations

REVIEW_STATUSES: dict[str, str] = {
    "new": "Не проверено",
    "in_review": "На проверке",
    "verified": "Проверено",
    "rejected": "Отклонено",
}

PRIORITIES: dict[str, str] = {
    "high": "Высокий",
    "medium": "Средний",
    "low": "Низкий",
}
PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}

RELIABILITY: dict[str, str] = {
    "A": "Первичный официальный источник",
    "B": "Официальный агрегатор",
    "C": "Вторичный источник",
}
TIER_RANK = {"A": 0, "B": 1, "C": 2}

FOLLOWUP_STATES: dict[str, str] = {
    "none": "Нет отметки",
    "escalated": "Передано на рассмотрение",
    "considered": "Рассмотрено",
}

SOURCE_STATUSES: dict[str, str] = {
    "approved": "Утверждён",
    "proposed": "Предложен",
    "suspended": "Приостановлен",
}

LINK_REASONS: dict[str, str] = {
    "first": "Первое появление",
    "url": "Та же ссылка в другой ленте",
    "lang_variant": "Языковая версия той же публикации",
    "content": "Идентичный текст",
    "near_dup": "Почти идентичный заголовок",
    "aggregator": "Перепубликация агрегатором",
    "manual": "Объединено аналитиком",
    "split": "Выделено аналитиком",
}

INSTITUTION_KINDS: dict[str, str] = {
    "central_bank": "Центральный банк",
    "supervisor": "Надзорный орган",
    "standard_setter": "Международный орган по стандартам",
    "international": "Международная организация",
}

LANGUAGES: dict[str, str] = {
    "en": "английский", "de": "немецкий", "fr": "французский", "it": "итальянский",
    "es": "испанский", "pt": "португальский", "nl": "нидерландский", "sv": "шведский",
    "no": "норвежский", "da": "датский", "fi": "финский", "pl": "польский",
    "tr": "турецкий", "ru": "русский", "ja": "японский", "zh": "китайский",
    "ko": "корейский", "ar": "арабский", "und": "не определён",
}

PAGE_STATUSES: dict[str, str] = {
    "pending": "Ожидает сохранения копии",
    "captured": "Копия страницы сохранена",
    "binary": "Сохранён файл (без извлечения текста)",
    "skipped": "Копия не снималась",
    "robots": "Запрещено robots.txt источника",
    "foreign_host": "Ссылка вне официального домена — копия не снималась",
    "failed": "Не удалось получить страницу",
}
