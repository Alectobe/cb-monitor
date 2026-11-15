"""Источники без RSS: разбор HTML-страницы со списком публикаций по декларативным правилам.

Правила задаются в реестре (поле ``html`` источника) — где на странице элементы списка, где в
элементе ссылка, заголовок и дата. Результат приводится к тому же виду, что и запись ленты,
поэтому дальше работает общий конвейер: нормализация, склейка, классификация, доказательства.

Разбор выполнен на стандартной библиотеке: небольшое дерево документа с позициями элементов в
исходном тексте (чтобы сохранить дословный фрагмент страницы) и подмножество CSS-селекторов:

    тег · .класс · #id · [атрибут] · [атрибут=значение] · [атрибут^=…] · [атрибут$=…] · [атрибут*=…]
    составные (li.news-item[data-id]) · потомок (пробел) · прямой потомок (>) · список через запятую

Если по правилам на странице ничего не найдено, это считается ошибкой источника: так
изменение вёрстки сайта видно в мониторинге, а не проходит незамеченным.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from html.parser import HTMLParser
from typing import Any, Iterator

from .feeds import ParsedFeed, RawEntry
from .pagetext import decode_html, detect_charset, html_fragment_text
from .timeutil import find_date, find_day_month

_VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
                   "source", "track", "wbr"})
_NO_TEXT = frozenset({"script", "style", "noscript", "template"})
# открывающий тег слева закрывает ещё не закрытый тег справа (в пределах ближайшего контейнера)
_AUTO_CLOSE = {
    "li": ({"li"}, {"ul", "ol", "menu"}),
    "dt": ({"dt", "dd"}, {"dl"}),
    "dd": ({"dt", "dd"}, {"dl"}),
    "tr": ({"tr", "td", "th"}, {"table", "tbody", "thead", "tfoot"}),
    "td": ({"td", "th"}, {"tr", "table"}),
    "th": ({"td", "th"}, {"tr", "table"}),
    "option": ({"option"}, {"select", "datalist", "optgroup"}),
    "p": ({"p"}, {"div", "section", "article", "li", "td", "blockquote", "body", "main"}),
}
_WS = re.compile(r"\s+")
MAX_ITEMS = 200


# ----------------------------------------------------------------------------- дерево документа


class Node:
    __slots__ = ("tag", "attrs", "parent", "children", "start", "end")

    def __init__(self, tag: str, attrs: dict[str, str], parent: "Node | None", start: int) -> None:
        self.tag = tag
        self.attrs = attrs
        self.parent = parent
        self.children: list[Node | str] = []
        self.start = start  # позиция открывающего тега в исходном тексте
        self.end = start    # позиция сразу за закрывающим тегом

    def get(self, name: str) -> str:
        return self.attrs.get(name) or ""

    @property
    def classes(self) -> list[str]:
        return self.get("class").split()

    def iter(self) -> Iterator["Node"]:
        """Все элементы-потомки в порядке документа."""
        stack = [c for c in reversed(self.children) if isinstance(c, Node)]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(c for c in reversed(node.children) if isinstance(c, Node))

    def text(self) -> str:
        parts: list[str] = []

        def walk(node: Node) -> None:
            for child in node.children:
                if isinstance(child, str):
                    parts.append(child)
                elif child.tag not in _NO_TEXT:
                    if child.tag in ("br", "p", "div", "li", "td", "span"):
                        parts.append(" ")
                    walk(child)

        walk(self)
        return _WS.sub(" ", "".join(parts)).strip()

    def ancestors(self) -> Iterator["Node"]:
        node = self.parent
        while node is not None and node.tag != "#root":
            yield node
            node = node.parent


class _TreeBuilder(HTMLParser):
    def __init__(self, source: str) -> None:
        super().__init__(convert_charrefs=True)
        self.source = source
        self._lines = [0]
        for match in re.finditer("\n", source):
            self._lines.append(match.end())
        self.root = Node("#root", {}, None, 0)
        self.stack: list[Node] = [self.root]

    def _pos(self) -> int:
        line, column = self.getpos()
        return self._lines[min(line, len(self._lines)) - 1] + column

    def _close(self, index: int, pos: int, end: int | None = None) -> None:
        for node in self.stack[index + 1:]:
            node.end = pos
        self.stack[index].end = pos if end is None else end
        del self.stack[index:]

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
        pos = self._pos()
        rule = _AUTO_CLOSE.get(tag)
        if rule:
            closes, boundary = rule
            for i in range(len(self.stack) - 1, 0, -1):
                open_tag = self.stack[i].tag
                if open_tag in closes:
                    self._close(i, pos)
                    break
                if open_tag in boundary:
                    break
        node = Node(tag, {k: (v or "") for k, v in attrs}, self.stack[-1], pos)
        self.stack[-1].children.append(node)
        if tag in _VOID:
            node.end = pos + len(self.get_starttag_text() or "")
        else:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs) -> None:  # noqa: ANN001
        pos = self._pos()
        node = Node(tag, {k: (v or "") for k, v in attrs}, self.stack[-1], pos)
        node.end = pos + len(self.get_starttag_text() or "")
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        pos = self._pos()
        close = self.source.find(">", pos)
        end = close + 1 if close >= 0 else pos
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                self._close(i, pos, end)
                return

    def handle_data(self, data: str) -> None:
        self.stack[-1].children.append(data)


def parse_html(source: str) -> Node:
    """Строит дерево документа. Терпим к незакрытым и лишним тегам."""
    builder = _TreeBuilder(source)
    try:
        builder.feed(source)
        builder.close()
    except Exception:  # noqa: BLE001 — повреждённая разметка: работаем с тем, что разобрано
        pass
    for node in builder.stack[1:]:
        node.end = len(source)
    builder.root.end = len(source)
    return builder.root


# ----------------------------------------------------------------------------- селекторы

_IDENT = r"[A-Za-z_][\w-]*|\*"
_PART = re.compile(
    r"\.(?P<cls>-?[A-Za-z_][\w-]*)"
    r"|#(?P<id>[\w-]+)"
    r"|\[\s*(?P<attr>[\w:-]+)\s*(?:(?P<op>[\^$*]?=)\s*(?P<q>['\"]?)(?P<val>[^\]]*?)(?P=q)\s*)?\]"
)


@dataclass(frozen=True)
class Compound:
    tag: str | None
    classes: tuple[str, ...]
    ident: str | None
    attrs: tuple[tuple[str, str | None, str], ...]  # (имя, оператор, значение)

    def matches(self, node: Node) -> bool:
        if self.tag and node.tag != self.tag:
            return False
        if self.ident and node.get("id") != self.ident:
            return False
        if self.classes:
            have = node.classes
            if any(c not in have for c in self.classes):
                return False
        for name, op, value in self.attrs:
            if name not in node.attrs:
                return False
            actual = node.attrs[name]
            if op is None:
                continue
            if op == "=" and actual != value:
                return False
            if op == "^=" and not (value and actual.startswith(value)):
                return False
            if op == "$=" and not (value and actual.endswith(value)):
                return False
            if op == "*=" and not (value and value in actual):
                return False
        return True


class SelectorError(ValueError):
    pass


def _parse_compound(text: str) -> Compound:
    match = re.match(_IDENT, text)
    tag = None
    rest = text
    if match:
        tag = None if match.group(0) == "*" else match.group(0).lower()
        rest = text[match.end():]
    classes: list[str] = []
    ident = None
    attrs: list[tuple[str, str | None, str]] = []
    pos = 0
    while pos < len(rest):
        part = _PART.match(rest, pos)
        if not part:
            raise SelectorError(f"не удалось разобрать селектор возле «{rest[pos:pos + 20]}»")
        if part.group("cls"):
            classes.append(part.group("cls"))
        elif part.group("id"):
            ident = part.group("id")
        else:
            attrs.append((part.group("attr").lower(), part.group("op"), part.group("val") or ""))
        pos = part.end()
    if tag is None and not classes and ident is None and not attrs and text != "*":
        raise SelectorError(f"пустой селектор: «{text}»")
    return Compound(tag, tuple(classes), ident, tuple(attrs))


def _split_top(text: str, separator: str) -> list[str]:
    """Делит по разделителю вне квадратных скобок."""
    parts, depth, current = [], 0, []
    for ch in text:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth = max(0, depth - 1)
        if ch == separator and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return parts


@dataclass(frozen=True)
class Selector:
    """Список альтернатив; каждая — цепочка (комбинатор, составной селектор), справа налево."""

    source: str
    alternatives: tuple[tuple[tuple[str, Compound], ...], ...]

    def matches(self, node: Node) -> bool:
        return any(_match_chain(node, chain, len(chain) - 1) for chain in self.alternatives)


def compile_selector(text: str) -> Selector:
    if not isinstance(text, str) or not text.strip():
        raise SelectorError("селектор не задан")
    alternatives = []
    for alternative in _split_top(text, ","):
        tokens = re.sub(r"\s*>\s*", " > ", alternative.strip())
        chain: list[tuple[str, Compound]] = []
        combinator = " "
        for token in [t for t in _split_top(tokens, " ") if t]:
            if token == ">":
                if not chain or combinator == ">":
                    raise SelectorError(f"лишний «>» в селекторе «{text}»")
                combinator = ">"
                continue
            chain.append((combinator, _parse_compound(token)))
            combinator = " "
        if not chain or combinator == ">":
            raise SelectorError(f"незавершённый селектор: «{text}»")
        alternatives.append(tuple(chain))
    return Selector(text, tuple(alternatives))


def _match_chain(node: Node, chain: tuple[tuple[str, Compound], ...], index: int) -> bool:
    combinator, compound = chain[index]
    if not compound.matches(node):
        return False
    if index == 0:
        return True
    if combinator == ">":
        parent = node.parent
        return parent is not None and parent.tag != "#root" and _match_chain(parent, chain, index - 1)
    return any(_match_chain(ancestor, chain, index - 1) for ancestor in node.ancestors())


def select(scope: Node, selector: Selector | str) -> list[Node]:
    compiled = compile_selector(selector) if isinstance(selector, str) else selector
    return [node for node in scope.iter() if compiled.matches(node)]


def select_one(scope: Node, selector: Selector | str) -> Node | None:
    compiled = compile_selector(selector) if isinstance(selector, str) else selector
    return next((node for node in scope.iter() if compiled.matches(node)), None)


# ----------------------------------------------------------------------------- правила источника


@dataclass(frozen=True)
class ListingConfig:
    item: Selector
    link: Selector | None = None
    title: Selector | None = None
    date: Selector | None = None
    date_attr: str | None = None
    date_format: str | None = None
    date_without_year: bool = False  # в списке только день и месяц: год подбирается по дате получения
    summary: Selector | None = None
    link_pattern: re.Pattern[str] | None = None
    limit: int = 60
    page_text: Selector | None = None  # блок с текстом на странице самой публикации (не списка)
    raw: dict[str, Any] = field(default_factory=dict, compare=False)


_KEYS = {"item", "link", "title", "date", "date_attr", "date_format", "date_without_year", "summary",
         "link_pattern", "limit", "page_text"}


def validate_config(raw: Any) -> ListingConfig:
    """Проверяет правила разбора. Бросает ValueError с понятным текстом."""
    if not isinstance(raw, dict) or not raw.get("item"):
        raise ValueError("для HTML-источника нужны правила разбора с обязательным полем item (селектор элемента списка)")
    unknown = set(raw) - _KEYS
    if unknown:
        raise ValueError("неизвестные поля в правилах разбора: " + ", ".join(sorted(unknown)))

    def selector(key: str) -> Selector | None:
        value = raw.get(key)
        if value in (None, ""):
            return None
        try:
            return compile_selector(value)
        except SelectorError as exc:
            raise ValueError(f"поле {key}: {exc}") from exc

    pattern = None
    if raw.get("link_pattern"):
        try:
            pattern = re.compile(str(raw["link_pattern"]))
        except re.error as exc:
            raise ValueError(f"поле link_pattern: некорректное регулярное выражение ({exc})") from exc
    date_format = raw.get("date_format") or None
    if date_format is not None and "%" not in str(date_format):
        raise ValueError("поле date_format: ожидается формат strptime, например %d.%m.%Y")
    try:
        limit = int(raw.get("limit", 60))
    except (TypeError, ValueError) as exc:
        raise ValueError("поле limit: ожидается целое число") from exc
    if not 1 <= limit <= MAX_ITEMS:
        raise ValueError(f"поле limit: от 1 до {MAX_ITEMS}")
    without_year = raw.get("date_without_year", False)
    if not isinstance(without_year, bool):
        raise ValueError("поле date_without_year: ожидается true или false")
    if without_year and not raw.get("date"):
        # год подбирается только к тексту элемента с датой, а не к любому числу рядом с названием месяца
        raise ValueError("поле date_without_year: укажите также поле date — селектор элемента с днём и месяцем")
    item = selector("item")
    assert item is not None
    return ListingConfig(
        item=item, link=selector("link"), title=selector("title"), date=selector("date"),
        date_attr=(str(raw["date_attr"]).lower() if raw.get("date_attr") else None),
        date_format=str(date_format) if date_format else None, date_without_year=without_year,
        summary=selector("summary"), link_pattern=pattern, limit=limit, page_text=selector("page_text"),
        raw=dict(raw),
    )


def _usable_href(href: str) -> bool:
    href = href.strip()
    return bool(href) and not href.startswith(("#", "javascript:", "mailto:", "tel:", "data:"))


def _link_of(item: Node, config: ListingConfig) -> Node | None:
    if config.link is not None:
        return select_one(item, config.link)
    if item.tag == "a" and _usable_href(item.get("href")):
        return item
    return next((n for n in item.iter() if n.tag == "a" and _usable_href(n.get("href"))), None)


def _iso_date(text: str, config: ListingConfig) -> str | None:
    """Дата элемента списка в виде ISO — по заданному формату либо распознаванием в тексте."""
    text = text.strip()
    if not text:
        return None
    if config.date_format:
        try:
            parsed = datetime.strptime(text, config.date_format)
        except ValueError:
            return find_date(text)
        has_time = any(code in config.date_format for code in ("%H", "%I", "%M"))
        return parsed.isoformat(timespec="minutes") if has_time else parsed.date().isoformat()
    return find_date(text)


def parse_listing(body: bytes, content_type: str | None, config: ListingConfig,
                  today: date | None = None) -> ParsedFeed:
    """Разбирает страницу со списком публикаций в записи того же вида, что и у лент.

    ``today`` — дата получения страницы; нужна только правилу ``date_without_year``.
    """
    charset = detect_charset(body, content_type)
    text = decode_html(body, content_type)
    root = parse_html(text)
    items = select(root, config.item)
    if not items:
        return ParsedFeed(ok=False, error=(
            f"На странице не найдено элементов по селектору «{config.item.source}». "
            "Вероятно, изменилась вёрстка сайта — проверьте правила разбора."))

    title_node = select_one(root, "title")
    feed = ParsedFeed(ok=True, format="html", title=title_node.text() if title_node else "",
                      language=(select_one(root, "html").get("lang") if select_one(root, "html") else None) or None)
    # байтовые смещения считаем, только если текст обратимо кодируется той же кодировкой
    try:
        reversible = text.encode(charset) == body
    except (LookupError, UnicodeEncodeError):
        reversible = False

    seen: set[str] = set()
    skipped = untitled = 0
    for item in items:
        if len(feed.entries) >= config.limit:
            break
        link = _link_of(item, config)
        href = link.get("href").strip() if link is not None else ""
        if not _usable_href(href):
            skipped += 1
            continue
        if config.link_pattern and not config.link_pattern.search(href):
            continue  # отбор по link_pattern задан правилами намеренно — это не повод для предупреждения
        if href in seen:
            continue

        title_source = select_one(item, config.title) if config.title is not None else link
        title = (title_source.text() if title_source is not None else "") or link.get("title")
        if not title:
            image = next((n for n in link.iter() if n.tag == "img" and n.get("alt").strip()), None)
            title = image.get("alt").strip() if image is not None else ""
        if not title:
            # заголовка нет на самой странице источника: не подменяем его окружающим текстом
            untitled += 1
            continue
        seen.add(href)
        if config.date is not None:
            date_node = select_one(item, config.date)
            date_text = "" if date_node is None else (date_node.get(config.date_attr) if config.date_attr else date_node.text())
        else:
            date_text = item.text()
        iso = _iso_date(date_text, config)
        basis = None
        if iso is None and config.date_without_year:
            iso = find_day_month(date_text, today)
            basis = "inferred_year" if iso else None
        summary_node = select_one(item, config.summary) if config.summary is not None else None

        entry = RawEntry(
            title=title[:1000], link=href, guid=None,
            summary_html=summary_node.text() if summary_node is not None else "",
            published_raw=(date_text[:255] if config.date is not None and date_text else iso), published_iso=iso,
            published_basis=basis,
        )
        fragment = text[item.start:item.end]
        entry.raw_fragment = fragment
        if reversible:
            entry.raw_start = len(text[:item.start].encode(charset))
            entry.raw_end = entry.raw_start + len(fragment.encode(charset))
        feed.entries.append(entry)

    if not feed.entries:
        return ParsedFeed(ok=False, error=(
            f"По селектору «{config.item.source}» найдено элементов: {len(items)}, но ни в одном нет подходящей ссылки "
            "с заголовком. Проверьте поля link, title и link_pattern."))
    notes = []
    if skipped:
        notes.append(f"Пропущено элементов без подходящей ссылки: {skipped}")
    if untitled:
        notes.append(f"Пропущено элементов без заголовка: {untitled}")
    feed.warning = "; ".join(notes) or None
    return feed


def extract_page_text(body: bytes, content_type: str | None, config: ListingConfig) -> str | None:
    """Текст публикации из блока её страницы, заданного правилом ``page_text``.

    Нужен там, где автоматическое выделение текста захватывает меню или подвал сайта. Возвращает
    None, если правила нет или блок на странице не найден (другой шаблон страницы, смена вёрстки), —
    тогда вызывающий код выделяет текст автоматически.
    """
    if config.page_text is None:
        return None
    text = decode_html(body, content_type)
    nodes = select(parse_html(text), config.page_text)
    if not nodes:
        return None
    found = {id(node) for node in nodes}
    outer = [node for node in nodes if not any(id(parent) in found for parent in node.ancestors())]
    parts = (html_fragment_text(text[node.start:node.end]) for node in outer)
    return "\n".join(part for part in parts if part).strip()


# ----------------------------------------------------------------------------- подбор правил

_CHROME = re.compile(r"nav|menu|footer|header|breadcrumb|sidebar|cookie|social|pagination|pager", re.I)


def _in_chrome(node: Node) -> bool:
    for ancestor in [node, *node.ancestors()]:
        if ancestor.tag in ("nav", "header", "footer", "aside"):
            return True
        if _CHROME.search(ancestor.get("class") + " " + ancestor.get("id") + " " + ancestor.get("role")):
            return True
    return False


def _compound_for(node: Node) -> str | None:
    usable = [c for c in node.classes if re.fullmatch(r"-?[A-Za-z_][\w-]*", c)]
    return f"{node.tag}.{usable[0]}" if usable else None


def suggest_listings(body: bytes, content_type: str | None, limit: int = 5) -> list[dict[str, Any]]:
    """Находит на странице повторяющиеся группы содержательных ссылок и предлагает селектор item.

    Помощник для составления правил: результат нужно проверить глазами.
    """
    root = parse_html(decode_html(body, content_type))
    groups: dict[str, list[Node]] = {}
    for node in root.iter():
        if node.tag != "a" or not _usable_href(node.get("href")) or len(node.text()) < 25 or _in_chrome(node):
            continue
        chain = [node, *list(node.ancestors())[:3]]
        signature = " > ".join((_compound_for(n) or n.tag) for n in reversed(chain))
        groups.setdefault(signature, []).append(node)

    suggestions = []
    for signature, anchors in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        if len(anchors) < 3:
            continue
        # берём самый внешний повторяющийся контейнер: в нём рядом со ссылкой обычно лежит и дата
        item_selector = None
        for candidate in [anchors[0], *list(anchors[0].ancestors())[:5]]:
            compound = _compound_for(candidate)
            if compound and abs(len(select(root, compound)) - len(anchors)) <= 1:
                item_selector = compound
        if item_selector is None:
            parent = anchors[0].parent
            if parent is not None and parent.tag in ("li", "tr", "article", "dd"):
                grand = parent.parent
                base = _compound_for(grand) if grand is not None else None
                item_selector = f"{base} > {parent.tag}" if base else None
        if item_selector is None:
            continue
        sample_item = next(iter(select(root, item_selector)), None)
        suggestions.append({
            "item": item_selector,
            "count": len(anchors),
            "structure": signature,
            "has_dates": bool(sample_item is not None and find_date(sample_item.text())),
            "samples": [a.text()[:120] for a in anchors[:3]],
        })
        if len(suggestions) >= limit:
            break
    return suggestions
