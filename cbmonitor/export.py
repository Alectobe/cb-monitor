"""Экспорт доказательной выборки: CSV, JSON, HTML-справка и ZIP-пакет со снимками.

Пакет самодостаточен: в нём карточки, справка для печати, сырые снимки источников и манифест
с sha256 каждого файла. Имя файла снимка совпадает с его sha256 — целостность проверяется
без обращения к системе.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from html import escape
from typing import Any, Sequence

from .constants import LANGUAGES
from .evidence import SnapshotStore

MAX_EVENTS = 1000
MAX_ZIP_EVENTS = 300
MAX_ZIP_BYTES = 300 * 1024 * 1024
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value: Any) -> str:
    """Тексты из внешних лент не должны исполняться в Excel как формулы."""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_FORMULA_PREFIXES) else text


def _topics(card: dict[str, Any]) -> str:
    return "; ".join(t["label"] for t in card.get("topics", []))


def _sources(card: dict[str, Any]) -> str:
    seen: list[str] = []
    for item in card.get("items", []):
        label = f"{item['institution']['short']} — {item['source']['name']} ({item['source']['tier']})"
        if label not in seen:
            seen.append(label)
    return "; ".join(seen)


def _primary(card: dict[str, Any]) -> dict[str, Any] | None:
    items = card.get("items") or []
    return next((i for i in items if i.get("is_primary")), items[0] if items else None)


def _snapshot_sha(card: dict[str, Any], kind: str) -> str:
    primary = _primary(card)
    if not primary:
        return ""
    evidence = primary["evidence"]
    snap = evidence["snapshot"] if kind == "feed" else evidence["page"]["snapshot"]
    return snap["sha256"] if snap else ""


def to_csv(cards: Sequence[dict[str, Any]], perms: frozenset[str]) -> bytes:
    """CSV для Excel: UTF-8 с BOM, разделитель «;»."""
    header = [
        "№ карточки", "Дата публикации (UTC)", "Точность даты", "Дата по источнику", "Дата получения (UTC)",
        "Страна", "Регион", "Институт", "Тип документа", "Заголовок", "Ссылка на первоисточник", "Язык",
        "Темы", "Приоритет", "Кем установлен приоритет", "Класс надёжности источника",
        "Замечаний к происхождению", "Статус проверки", "Проверил", "Дата проверки (UTC)",
        "Комментарий аналитика", "Материалов в карточке", "Источники", "sha256 снимка ленты",
        "sha256 копии страницы", "Сохранённый фрагмент",
    ]
    if "followup:read" in perms:
        header += ["Отметка о рассмотрении", "Обоснование передачи"]
    if "decision:read" in perms:
        header += ["Решение", "Решение принял", "Дата решения (UTC)"]

    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=";", quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    writer.writerow(header)
    for card in cards:
        inst, review = card["institution"], card["review"]
        precision = card["published_precision"]
        if card.get("published_basis") == "inferred_year":
            precision += "; год определён по дате получения"
        row = [
            card["id"], card["published_at"] or "", precision, card["published_local"] or "",
            card["first_seen_at"], inst["country"], inst["region"], inst["name_ru"], card["doc_type"]["label"],
            card["title"], card["url"], LANGUAGES.get(card["language"], card["language"]), _topics(card),
            card["priority"]["label"], "аналитик" if card["priority"]["origin"] == "analyst" else "автоматически",
            card["reliability"]["class"], card["reliability"]["flags"], review["label"], review["by"] or "",
            review["at"] or "", (review["last_comment"] or {}).get("body", ""), card["item_count"],
            _sources(card), _snapshot_sha(card, "feed"), _snapshot_sha(card, "page"), card["excerpt"],
        ]
        if "followup:read" in perms:
            followup = card.get("followup") or {}
            row += [followup.get("label", ""), followup.get("note") or ""]
        if "decision:read" in perms:
            decision = card.get("decision") or {}
            row += [decision.get("text") or "", decision.get("by") or "", decision.get("at") or ""]
        writer.writerow([_csv_safe(v) for v in row])
    return b"\xef\xbb\xbf" + buffer.getvalue().encode("utf-8")


def to_json(cards: Sequence[dict[str, Any]], meta: dict[str, Any]) -> bytes:
    return json.dumps({"meta": meta, "cards": list(cards)}, ensure_ascii=False, indent=2).encode("utf-8")


# ----------------------------------------------------------------------------- HTML-справка

_CSS = """
body{font:14px/1.5 "Segoe UI",Arial,sans-serif;color:#1a2330;max-width:960px;margin:32px auto;padding:0 24px}
h1{font-size:22px;margin:0 0 4px} h2{font-size:16px;margin:28px 0 10px;border-bottom:1px solid #cfd6df;padding-bottom:4px}
.meta{color:#5a6675;margin:0 0 16px} .note{background:#f3f5f8;border-left:3px solid #8a96a6;padding:8px 12px;font-size:13px}
table.kv{border-collapse:collapse} table.kv td{padding:2px 14px 2px 0;vertical-align:top} table.kv td:first-child{color:#5a6675;white-space:nowrap}
article{border:1px solid #d5dbe3;border-radius:6px;padding:14px 16px;margin:0 0 14px;break-inside:avoid}
article h3{font-size:15px;margin:0 0 6px} .line{color:#5a6675;font-size:13px;margin:0 0 6px}
.tag{display:inline-block;border:1px solid #c3cbd6;border-radius:10px;padding:0 8px;margin:0 4px 4px 0;font-size:12px}
.high{border-color:#b3261e;color:#b3261e} .medium{border-color:#9a6700;color:#9a6700}
blockquote{margin:8px 0;padding:6px 12px;border-left:3px solid #c3cbd6;color:#2c3948;white-space:pre-wrap;font-size:13px}
.prov{font-size:12px;color:#5a6675;word-break:break-all} code{font:12px Consolas,monospace}
a{color:#0b57a4} @media print{body{margin:0} a{color:inherit;text-decoration:none}}
"""


def _link(url: str | None, text: str) -> str:
    if url and url.lower().startswith(("http://", "https://")):
        return f'<a href="{escape(url, quote=True)}" rel="noopener noreferrer">{escape(text)}</a>'
    return escape(text)


def _date_text(card: dict[str, Any]) -> str:
    if not card["published_at"]:
        return "дата не указана источником; получено " + card["first_seen_at"]
    if card.get("published_basis") == "inferred_year":
        return f"{card['published_local']} (день и месяц по источнику, год определён по дате получения)"
    if card["published_precision"] == "date":
        return f"{card['published_local']} (дата по источнику)"
    return f"{card['published_at']} (по источнику: {card['published_local']})"


def to_html(cards: Sequence[dict[str, Any]], meta: dict[str, Any], perms: frozenset[str]) -> bytes:
    parts = [
        "<!doctype html><html lang='ru'><head><meta charset='utf-8'>",
        "<title>Доказательная выборка публикаций</title>", f"<style>{_CSS}</style></head><body>",
        "<h1>Доказательная выборка публикаций зарубежных регуляторов</h1>",
        f"<p class='meta'>Сформировано {escape(meta['generated_at'])} · {escape(meta['generated_by'])} · "
        f"карточек: {len(cards)} · {escape(meta['app'])}</p>",
        "<p class='note'>Выборка подготовлена автоматизированным инструментом мониторинга. Тема, тип документа и "
        "приоритет присвоены по формальным правилам и служат навигацией; статус проверки и комментарии внесены "
        "аналитиком. Документ не содержит экспертных или надзорных выводов и не заменяет анализ первоисточников.</p>",
        "<h2>Критерии отбора</h2>",
    ]
    criteria = meta.get("criteria") or {}
    if criteria:
        parts.append("<table class='kv'>")
        parts += [f"<tr><td>{escape(str(k))}</td><td>{escape(str(v))}</td></tr>" for k, v in criteria.items()]
        parts.append("</table>")
    else:
        parts.append("<p>Без ограничений (вся лента).</p>")
    parts.append("<h2>Хронология</h2>")

    for card in cards:
        inst, review = card["institution"], card["review"]
        parts.append("<article>")
        parts.append(f"<h3>№{card['id']}. {_link(card['url'], card['title'])}</h3>")
        if card.get("title_ru"):
            parts.append(f"<p class='line'>Перевод заголовка (ИИ, требует проверки): {escape(card['title_ru'])}</p>")
        parts.append(
            f"<p class='line'>{escape(_date_text(card))} · {escape(inst['name_ru'])} ({escape(inst['country'])}) · "
            f"{escape(card['doc_type']['label'])} · язык: {escape(LANGUAGES.get(card['language'], card['language']))}</p>")
        tags = [f"<span class='tag {escape(card['priority']['level'])}'>Приоритет: {escape(card['priority']['label'])}"
                f"{' (установлен аналитиком)' if card['priority']['origin'] == 'analyst' else ''}</span>",
                f"<span class='tag'>Надёжность: {escape(card['reliability']['class'])} — {escape(card['reliability']['label'])}</span>",
                f"<span class='tag'>Проверка: {escape(review['label'])}"
                f"{' — ' + escape(review['by']) if review['by'] else ''}</span>"]
        tags += [f"<span class='tag'>{escape(t['label'])}</span>" for t in card.get("topics", [])]
        parts.append("<p>" + "".join(tags) + "</p>")
        if card["excerpt"]:
            origin = "со страницы первоисточника" if card.get("excerpt_origin") == "page" else "из ленты источника"
            parts.append(f"<blockquote>{escape(card['excerpt'])}</blockquote>"
                         f"<p class='prov'>Фрагмент сохранён {origin}.</p>")
        for comment in card.get("comments", []):
            parts.append(f"<p><b>{escape(comment['author'])}</b> ({escape(comment['at'])}): {escape(comment['body'])}</p>")
        if "followup:read" in perms and (card.get("followup") or {}).get("state", "none") != "none":
            followup = card["followup"]
            parts.append(f"<p><b>Отметка:</b> {escape(followup['label'])}"
                         f"{' — ' + escape(followup['note']) if followup.get('note') else ''}</p>")
        if "decision:read" in perms and (card.get("decision") or {}).get("text"):
            decision = card["decision"]
            parts.append(f"<p><b>Решение</b> ({escape(decision.get('by') or '')}, {escape(decision.get('at') or '')}): "
                         f"{escape(decision['text'])}</p>")
        for item in card.get("items", []):
            evidence = item["evidence"]
            snap, page = evidence["snapshot"], evidence["page"]["snapshot"]
            line = (f"Источник: {escape(item['institution']['short'])} — {escape(item['source']['name'])} "
                    f"(класс {escape(item['source']['tier'])}); получено {escape(item['first_seen_at'])}; "
                    f"{escape(item['link']['label'])}")
            if snap:
                line += f"; снимок ленты sha256 <code>{escape(snap['sha256'])}</code>"
            if page:
                line += f"; копия страницы sha256 <code>{escape(page['sha256'])}</code>"
            parts.append(f"<p class='prov'>{line}</p>")
        parts.append("</article>")
    parts.append("</body></html>")
    return "\n".join(parts).encode("utf-8")


# ----------------------------------------------------------------------------- ZIP-пакет

_README = """Доказательная выборка ЦБ-Монитора
=================================

report.html    справка для чтения и печати
cards.csv      таблица карточек (Excel: UTF-8, разделитель «;»)
cards.json     полные данные карточек, включая происхождение
manifest.json  перечень файлов пакета с sha256
snapshots/     сырые ответы источников в том виде, в каком они получены

Проверка целостности снимка: имя файла — это sha256 его содержимого.
  Windows:      certutil -hashfile snapshots\\feed\\<файл> SHA256
  Linux/macOS:  sha256sum snapshots/feed/<файл>
Для каждого материала в cards.json указаны смещения raw_start/raw_end: байты снимка ленты
в этом диапазоне — дословная запись, из которой получена карточка.
"""


def to_zip(cards: Sequence[dict[str, Any]], meta: dict[str, Any], perms: frozenset[str],
           store: SnapshotStore) -> bytes:
    files: list[dict[str, Any]] = []
    total = 0
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        def add(path: str, data: bytes, **extra: Any) -> None:
            nonlocal total
            total += len(data)
            if total > MAX_ZIP_BYTES:
                raise ValueError("Пакет превышает допустимый размер — сузьте выборку")
            archive.writestr(path, data)
            files.append({"path": path, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data), **extra})

        add("README.txt", _README.encode("utf-8"))
        add("report.html", to_html(cards, meta, perms))
        add("cards.csv", to_csv(cards, perms))
        add("cards.json", to_json(cards, meta))

        seen: set[str] = set()
        missing: list[str] = []
        for card in cards:
            for item in card.get("items", []):
                evidence = item["evidence"]
                for snap in (evidence["snapshot"], evidence["version_snapshot"], evidence["page"]["snapshot"]):
                    if not snap or snap["sha256"] in seen:
                        continue
                    seen.add(snap["sha256"])
                    try:
                        data = store.read(snap["file"])
                    except (OSError, ValueError):
                        missing.append(snap["sha256"])
                        continue
                    suffix = snap["file"].rsplit(".", 1)[-1]
                    add(f"snapshots/{snap['kind']}/{snap['sha256']}.{suffix}", data, kind=snap["kind"],
                        source_url=snap["url"], fetched_at=snap["fetched_at"],
                        intact=hashlib.sha256(data).hexdigest() == snap["sha256"])
        manifest = {**meta, "files": files, "missing_snapshots": missing}
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    return buffer.getvalue()
