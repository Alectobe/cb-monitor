"""Классификация по правилам: темы, тип документа, приоритет — с основаниями.

Каждое решение классификатора объяснимо: для темы хранится, какие термины и где сработали
(с позициями в заголовке и сохранённом фрагменте), для приоритета — из каких слагаемых
сложился балл. Аналитик видит основание и может поправить результат вручную.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

_CJK = re.compile(r"[぀-ヿ㐀-䶿一-鿿가-힯]")
_WORD_CHAR = r"[^\W_]"
_SEP = r"[\s\-‐-―]+"  # пробел или дефис между словами термина


@dataclass(frozen=True)
class Term:
    text: str
    weight: float
    pattern: re.Pattern[str]
    probe: str
    case_sensitive: bool

    def find(self, haystack: str, haystack_lower: str, limit: int = 3) -> list[tuple[int, int]]:
        if not haystack:
            return []
        if self.case_sensitive:
            if self.probe not in haystack:
                return []
        elif self.probe not in haystack_lower:
            return []
        out: list[tuple[int, int]] = []
        for m in self.pattern.finditer(haystack):
            out.append((m.start(), m.end()))
            if len(out) >= limit:
                break
        return out


def _overlaps(span: tuple[int, int], used: list[tuple[int, int]]) -> bool:
    return any(span[0] < end and start < span[1] for start, end in used)


def compile_term(text: str, weight: float = 1.0) -> Term:
    """Компилирует термин таксономии в регулярное выражение (см. синтаксис в taxonomy.yaml)."""
    raw = str(text).strip()
    if not raw:
        raise ValueError("пустой термин")
    words = raw.split()
    letters = "".join(ch for ch in raw if ch.isalpha())
    case_sensitive = bool(letters) and letters.isupper() and len(letters) <= 6 and not _CJK.search(raw)

    parts: list[str] = []
    probe = ""
    for word in words:
        wildcard = word.endswith("*")
        core = word[:-1] if wildcard else word
        if not core:
            raise ValueError(f"некорректный термин: {raw!r}")
        parts.append(re.escape(core) + (f"{_WORD_CHAR}*" if wildcard else ""))
        if len(core) > len(probe):
            probe = core
    body = _SEP.join(parts)
    if _CJK.search(raw):
        pattern = body
    else:
        pattern = f"(?<!{_WORD_CHAR}){body}(?!{_WORD_CHAR})"
    flags = re.UNICODE if case_sensitive else re.UNICODE | re.IGNORECASE
    return Term(
        text=raw,
        weight=weight,
        pattern=re.compile(pattern, flags),
        probe=probe if case_sensitive else probe.lower(),
        case_sensitive=case_sensitive,
    )


@dataclass
class TopicDef:
    code: str
    label: str
    short: str
    weight: int
    terms: list[Term] = field(default_factory=list)


@dataclass
class DocTypeDef:
    code: str
    label: str
    short: str
    points: int
    url_decisive: bool = False
    url_patterns: list[re.Pattern[str]] = field(default_factory=list)
    title_terms: list[Term] = field(default_factory=list)
    title_regex: list[re.Pattern[str]] = field(default_factory=list)
    cap: str | None = None  # потолок приоритета для типа документа


@dataclass
class PriorityRule:
    code: str
    label: str
    points: int
    terms: list[Term] = field(default_factory=list)
    uncapped: bool = False  # триггер снимает потолок типа документа


_LEVEL_RANK = {"low": 0, "medium": 1, "high": 2}
_LEVEL_LABEL = {"low": "Низкий", "medium": "Средний", "high": "Высокий"}


class TaxonomyError(ValueError):
    pass


class Taxonomy:
    def __init__(self, data: dict[str, Any]) -> None:
        try:
            self.version = str(data["version"])
            scoring = data.get("scoring", {})
            self.strong = float(scoring.get("strong", 2.0))
            self.weak = float(scoring.get("weak", 1.0))
            self.title_multiplier = float(scoring.get("title_multiplier", 1.5))
            self.threshold = float(scoring.get("threshold", 2.0))
            self.max_topics = int(scoring.get("max_topics", 4))
            self.long_text_chars = int(scoring.get("long_text_chars", 600))

            self.topics: dict[str, TopicDef] = {}
            for t in data["topics"]:
                terms = [compile_term(x, self.strong) for x in t.get("strong", [])]
                terms += [compile_term(x, self.weak) for x in t.get("weak", [])]
                self.topics[t["code"]] = TopicDef(
                    code=t["code"], label=t["label"], short=t.get("short", t["label"]),
                    weight=int(t.get("weight", 0)), terms=terms,
                )

            self.doc_types: dict[str, DocTypeDef] = {}
            for d in data["doc_types"]:
                self.doc_types[d["code"]] = DocTypeDef(
                    code=d["code"], label=d["label"], short=d.get("short", d["label"]),
                    points=int(d.get("points", 0)), url_decisive=bool(d.get("url_decisive", False)),
                    url_patterns=[re.compile(p, re.I) for p in d.get("url_patterns", [])],
                    title_terms=[compile_term(x) for x in d.get("title", [])],
                    title_regex=[re.compile(p) for p in d.get("title_regex", [])],
                    cap=d.get("cap"),
                )
                if d.get("cap") not in (None, "low", "medium"):
                    raise TaxonomyError(f"doc_types.{d['code']}.cap: допустимо low или medium")
            if "other" not in self.doc_types:
                self.doc_types["other"] = DocTypeDef(code="other", label="Иное", short="Иное", points=0)

            pr = data["priority"]
            self.thresholds = {k: int(v) for k, v in pr["thresholds"].items()}
            self.institution_points = {int(k): int(v) for k, v in pr.get("institution_points", {}).items()}
            self.topics_counted = int(pr.get("topics_counted", 2))
            self.triggers = [self._rule(r) for r in pr.get("triggers", [])]
            self.penalties = [self._rule(r) for r in pr.get("penalties", [])]
        except (KeyError, TypeError, re.error) as exc:
            raise TaxonomyError(f"Ошибка в таксономии: {exc!r}") from exc

    @staticmethod
    def _rule(r: dict[str, Any]) -> PriorityRule:
        return PriorityRule(code=r["code"], label=r["label"], points=int(r["points"]),
                            terms=[compile_term(x) for x in r.get("terms", [])],
                            uncapped=bool(r.get("uncapped", False)))

    @classmethod
    def load(cls, path: Path) -> "Taxonomy":
        with open(path, encoding="utf-8") as fh:
            return cls(yaml.safe_load(fh))

    # ------------------------------------------------------------------ справочники для API

    def topic_label(self, code: str) -> str:
        t = self.topics.get(code)
        return t.label if t else code

    def topic_short(self, code: str) -> str:
        t = self.topics.get(code)
        return t.short if t else code

    def doc_type_label(self, code: str) -> str:
        d = self.doc_types.get(code)
        return d.label if d else code

    def doc_type_short(self, code: str) -> str:
        d = self.doc_types.get(code)
        return d.short if d else code

    # ------------------------------------------------------------------ классификация

    def classify(
        self,
        title: str,
        text: str,
        url: str = "",
        *,
        source_doc_type: str | None = None,
        source_doc_type_default: str | None = None,
        topic_hints: dict[str, float] | None = None,
        institution_weight: int = 1,
    ) -> dict[str, Any]:
        title = title or ""
        text = text or ""
        title_l, text_l = title.lower(), text.lower()
        doc_type = self._doc_type(title, title_l, url or "", source_doc_type, source_doc_type_default)
        topics = self._topics(title, title_l, text, text_l, topic_hints or {})
        priority = self._priority(doc_type["code"], topics, title, title_l, text, text_l, institution_weight)
        return {"taxonomy_version": self.version, "doc_type": doc_type, "topics": topics, "priority": priority}

    def _doc_type(self, title: str, title_l: str, url: str, strict: str | None, default: str | None) -> dict[str, Any]:
        if strict and strict in self.doc_types:
            return {"code": strict, "basis": {"kind": "source"}}
        for dt in self.doc_types.values():
            if dt.url_decisive:
                for rx in dt.url_patterns:
                    if rx.search(url):
                        return {"code": dt.code, "basis": {"kind": "url", "pattern": rx.pattern}}
        for dt in self.doc_types.values():
            for term in dt.title_terms:
                hits = term.find(title, title_l, 1)
                if hits:
                    return {"code": dt.code, "basis": {"kind": "title", "term": term.text,
                                                       "start": hits[0][0], "end": hits[0][1]}}
            for rx in dt.title_regex:
                m = rx.search(title)
                if m:
                    return {"code": dt.code, "basis": {"kind": "title", "term": m.group(0),
                                                       "start": m.start(), "end": m.end()}}
        for dt in self.doc_types.values():
            if not dt.url_decisive:
                for rx in dt.url_patterns:
                    if rx.search(url):
                        return {"code": dt.code, "basis": {"kind": "url", "pattern": rx.pattern}}
        if default and default in self.doc_types:
            return {"code": default, "basis": {"kind": "source_default"}}
        return {"code": "other", "basis": {"kind": "default"}}

    def _topics(self, title: str, title_l: str, text: str, text_l: str, hints: dict[str, float]) -> list[dict[str, Any]]:
        long_text = len(text) > self.long_text_chars
        found: list[dict[str, Any]] = []
        for topic in self.topics.values():
            score = 0.0
            matches: list[dict[str, Any]] = []
            title_hits = 0
            text_terms = 0
            used_title: list[tuple[int, int]] = []
            used_text: list[tuple[int, int]] = []
            for term in topic.terms:
                # одно и то же место текста засчитывается один раз, даже если под него подходят
                # несколько терминов («climate*» и франц. «climat*»); сильные термины идут первыми
                t_hits = [h for h in term.find(title, title_l) if not _overlaps(h, used_title)]
                x_hits = [h for h in term.find(text, text_l) if not _overlaps(h, used_text)]
                used_title.extend(t_hits)
                used_text.extend(x_hits)
                if t_hits:
                    score += term.weight * self.title_multiplier
                    title_hits += 1
                elif x_hits:
                    score += term.weight
                    text_terms += 1
                for start, end in t_hits:
                    matches.append({"term": term.text, "field": "title", "start": start, "end": end})
                for start, end in x_hits:
                    matches.append({"term": term.text, "field": "text", "start": start, "end": end})
            hint = float(hints.get(topic.code, 0) or 0)
            score += hint
            if score < self.threshold:
                continue
            # в длинном тексте единичное упоминание — слабое свидетельство
            if long_text and not title_hits and not hint and text_terms < 2:
                continue
            matches.sort(key=lambda m: (m["field"] != "title", m["start"]))
            entry: dict[str, Any] = {"code": topic.code, "score": round(score, 2), "matches": matches[:8]}
            if hint:
                entry["hint"] = hint
            found.append(entry)
        found.sort(key=lambda e: e["score"], reverse=True)
        return found[: self.max_topics]

    def _priority(self, doc_type: str, topics: list[dict[str, Any]], title: str, title_l: str,
                  text: str, text_l: str, institution_weight: int) -> dict[str, Any]:
        reasons: list[dict[str, Any]] = []
        dt = self.doc_types.get(doc_type)
        if dt and dt.points:
            reasons.append({"code": "doc_type", "label": f"Тип документа: {dt.short}", "points": dt.points})
        inst = self.institution_points.get(int(institution_weight or 1), 0)
        if inst:
            reasons.append({"code": "institution", "label": "Системная значимость института", "points": inst})
        weighted = sorted(
            ((self.topics[t["code"]].weight, t["code"]) for t in topics if t["code"] in self.topics),
            reverse=True,
        )
        for weight, code in weighted[: self.topics_counted]:
            if weight:
                reasons.append({"code": f"topic:{code}", "label": f"Тема: {self.topics[code].short}", "points": weight})
        uncapped = False
        for rule in self.triggers + self.penalties:
            hit = self._first_hit(rule, title, title_l, text, text_l)
            if hit:
                reasons.append({"code": f"rule:{rule.code}", "label": rule.label, "points": rule.points, **hit})
                uncapped = uncapped or rule.uncapped
        raw = sum(r["points"] for r in reasons)
        score = max(0, min(100, raw))
        if score >= self.thresholds.get("high", 60):
            level = "high"
        elif score >= self.thresholds.get("medium", 30):
            level = "medium"
        else:
            level = "low"
        if dt and dt.cap and not uncapped and _LEVEL_RANK[level] > _LEVEL_RANK[dt.cap]:
            level = dt.cap
            reasons.append({"code": "cap", "points": 0,
                            "label": f"Потолок для типа «{dt.short}»: не выше уровня «{_LEVEL_LABEL[dt.cap]}»"})
        return {"level": level, "score": score, "reasons": reasons}

    @staticmethod
    def _first_hit(rule: PriorityRule, title: str, title_l: str, text: str, text_l: str) -> dict[str, Any] | None:
        for term in rule.terms:
            hits = term.find(title, title_l, 1)
            if hits:
                return {"term": term.text, "field": "title", "start": hits[0][0], "end": hits[0][1]}
        for term in rule.terms:
            hits = term.find(text, text_l, 1)
            if hits:
                return {"term": term.text, "field": "text", "start": hits[0][0], "end": hits[0][1]}
        return None


@lru_cache(maxsize=4)
def _load_cached(path: str, mtime: float) -> Taxonomy:
    return Taxonomy.load(Path(path))


def get_taxonomy(path: Path) -> Taxonomy:
    """Таксономия с кешем по времени изменения файла: правка YAML подхватывается без перезапуска."""
    return _load_cached(str(path), path.stat().st_mtime)
