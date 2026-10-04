"""Where UI texts appear: shared core of the Angular and Razor template parsers.

A template parser first replaces every translation-key expression it
recognises (``{{ 'invoice.send' | translate }}``, ``@Localizer["Save"]``) with
an opaque token, which keeps the markup parseable even where the expression
itself is not valid HTML (Razor's ``placeholder="@Localizer["Search"]"``).
The markup is then walked once, and every token, framework attribute and
literal label text is recorded with its position on the screen: the element
kind (button, table header, ...), its enclosing form/dialog/card/table and
the nearest heading before it.

Fact shapes (one screen = one ``component``, e.g. "InvoiceComponent"):

- ``InvoiceComponent`` / ``shows label [invoice.send]`` /
  ``invoice.send (button in form 'invoiceForm' under heading 'Send invoice')``,
  object_ref = the key
- ``invoice.send`` / ``shown in [InvoiceComponent]`` / ``button in form ...``,
  object_ref = the component: the link from a translation key (and so, via
  the translation facts on the same key, from its translated text) to the
  screen showing it
- ``InvoiceComponent`` / ``shows text [Cancel]`` / ``Cancel (button ...)`` for
  literal, untranslated label texts
- ``Invoice/Send view`` / ``shows property label [Amount]`` / ``Amount (label ...)``
  for Razor's model-driven labels (``asp-for``, ``Html.DisplayNameFor``)

The revision engine keys a fact by (subject, predicate) within one file, so
the key or text is part of each predicate: every usage stays its own fact,
and a key used several times in one template is one fact listing each
position.
"""

import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Literal

from bs4 import BeautifulSoup, Tag
from bs4.element import Comment, NavigableString, PreformattedString

from know_your_project.domain.artifacts import FactCandidate, Provenance

from ._common import clean, make_fact

UsageKind = Literal["key", "property", "text"]

_TOKEN = "{}"
_TOKEN_RE = re.compile("(\\d+)")
_MAX_POSITIONS = 5
_MAX_TEXT = 100
_MAX_CONTAINERS = 2
_HAS_LETTER = re.compile(r"[^\W\d_]")
# Leftover template syntax: text holding any of it is an expression, not a label.
_CODE_TEXT = re.compile(r"\{\{|\}\}|@|=>|\(\)|;")

_HEADINGS = ["h1", "h2", "h3", "h4", "h5", "h6", "mat-card-title", "mat-dialog-title", "legend"]
_SKIPPED_PARENTS = frozenset({"script", "style", "mat-icon", "svg"})

# Element kinds that describe what a text *is* on screen. Weak kinds (text,
# paragraph, cell) are only used when no strong kind is found on the element
# itself or up to three levels above it (a <span> inside a <button> is the
# button's text).
_STRONG_KINDS = {
    "button": "button", "a": "link", "label": "label", "mat-label": "form field label",
    "legend": "fieldset legend", "th": "table header", "mat-header-cell": "table header",
    "h1": "heading", "h2": "heading", "h3": "heading", "h4": "heading", "h5": "heading",
    "h6": "heading", "mat-card-title": "card title", "mat-card-subtitle": "card subtitle",
    "mat-dialog-title": "dialog title", "mat-option": "option", "option": "option",
    "mat-error": "error message", "mat-hint": "hint", "mat-checkbox": "checkbox",
    "mat-radio-button": "radio button", "mat-slide-toggle": "toggle", "mat-tab": "tab",
    "mat-step": "step", "mat-panel-title": "panel title", "mat-chip": "chip",
    "caption": "table caption", "summary": "summary", "dt": "term",
}
_STRONG_ATTRIBUTES = {
    "mat-menu-item": "menu item", "mat-dialog-title": "dialog title",
    "mat-header-cell": "table header", "*matheadercelldef": "table header",
    "mat-button": "button", "mat-raised-button": "button", "mat-flat-button": "button",
    "mat-stroked-button": "button", "mat-icon-button": "button",
}
_WEAK_KINDS = {
    "p": "paragraph", "td": "table cell", "mat-cell": "table cell", "li": "list item",
    "dd": "description", "small": "note",
}
_ATTRIBUTE_KINDS = {
    "placeholder": "input placeholder", "title": "title", "mattooltip": "tooltip",
    "ngbtooltip": "tooltip", "ptooltip": "tooltip", "tooltip": "tooltip",
    "aria-label": "aria label", "alt": "image alt text", "matbadge": "badge",
}
_WEAK_KIND_NAMES = frozenset({"text", *_WEAK_KINDS.values()})
# Attributes whose literal (unbound) value is itself a visible text.
_TEXT_ATTRIBUTES = frozenset({*_ATTRIBUTE_KINDS, "label"})


def _normalized_attribute(name: str) -> str:
    """"[matTooltip]" / "attr.aria-label" / "i18n-title" -> "mattooltip" / "aria-label" / ..."""
    name = name.strip("[]()*").casefold()
    for prefix in ("attr.", "bind-", ":"):
        name = name.removeprefix(prefix)
    return name


@dataclass
class Tokenizer:
    """Replaces recognised key expressions with tokens, remembering each key."""

    usages: list[tuple[UsageKind, str]] = field(default_factory=list)

    def replace(
        self,
        pattern: re.Pattern[str],
        content: str,
        key_of: Callable[[re.Match[str]], str | None],
        kind: UsageKind = "key",
    ) -> str:
        def substitute(match: re.Match[str]) -> str:
            key = key_of(match)
            if not key or not key.strip():
                return match.group(0)
            self.usages.append((kind, key.strip()))
            return _TOKEN.format(len(self.usages) - 1)

        return pattern.sub(substitute, content)

    def tokens_in(self, text: str) -> list[tuple[UsageKind, str]]:
        # Bounds-checked: a file could itself contain token-like characters.
        indexes = (int(m.group(1)) for m in _TOKEN_RE.finditer(text))
        return [self.usages[i] for i in indexes if i < len(self.usages)]

    def resolved(self, text: str) -> str:
        """Text with every token put back as its key."""
        return _TOKEN_RE.sub(
            lambda m: self.usages[i][1] if (i := int(m.group(1))) < len(self.usages) else "",
            text,
        )


def _classes(tag: Tag) -> set[str]:
    return set(str(tag.get("class") or "").casefold().split())


def _attributes(tag: Tag) -> dict[str, str]:
    return {name.casefold(): str(value) for name, value in tag.attrs.items()}


@dataclass(frozen=True)
class Usage:
    kind: UsageKind
    key: str
    position: str


# A framework hook yielding (usage kind, key, attribute) for keys expressed
# as attributes (translate="key", i18n="@@id", asp-for="Amount"); attribute
# None means the key is the element's own text.
AttributeKeys = Callable[[Tag, dict[str, str]], Iterable[tuple[UsageKind, str, str | None]]]


class TemplateScanner:
    def __init__(self, markup: str, tokens: Tokenizer, attribute_keys: AttributeKeys) -> None:
        self._tokens = tokens
        self._attribute_keys = attribute_keys
        self._soup = BeautifulSoup(markup, "html.parser", multi_valued_attributes=None)
        # Precomputed in one document-order pass: Tag.find_previous per usage
        # is quadratic on large templates.
        self._previous_heading: dict[int, Tag | None] = {}
        self._containers: dict[int, str | None] = {}
        last: Tag | None = None
        for node in self._soup.descendants:
            if isinstance(node, Tag):
                self._previous_heading[id(node)] = last
                if node.name.casefold() in _HEADINGS:
                    last = node

    # -- labels of headings and containers ----------------------------------

    def _label(self, tag: Tag) -> str | None:
        raw = tag.get_text(" ", strip=True)
        keys = [key for kind, key in self._tokens.tokens_in(raw) if kind == "key"]
        if keys:
            return ", ".join(keys)
        text = clean(raw)
        if not text or _CODE_TEXT.search(text) or not _HAS_LETTER.search(text):
            return None
        return text[:80]

    def _titled(self, tag: Tag, selector: str) -> str | None:
        title = tag.select_one(selector)
        return self._label(title) if isinstance(title, Tag) else None

    def _container(self, tag: Tag) -> str | None:
        name = (tag.name or "").casefold()
        attrs = _attributes(tag)
        classes = _classes(tag)
        if name == "form" or "[formgroup]" in attrs or "formgroup" in attrs:
            form = next(
                (attrs[a] for a in ("[formgroup]", "formgroup", "name", "id") if attrs.get(a)),
                None,
            )
            return f"form '{form}'" if form else "form"
        if "dialog" in name or "mat-dialog-content" in attrs or "modal" in classes:
            title = self._titled(tag, "[mat-dialog-title], mat-dialog-title, .modal-title")
            return f"dialog '{title}'" if title else "dialog"
        if name == "mat-card" or "card" in classes:
            title = self._titled(tag, "mat-card-title, .card-title, .card-header")
            return f"card '{title}'" if title else "card"
        if name == "fieldset":
            title = self._titled(tag, "legend")
            return f"fieldset '{title}'" if title else "fieldset"
        if name == "mat-expansion-panel":
            title = self._titled(tag, "mat-panel-title")
            return f"panel '{title}'" if title else "panel"
        if name in ("mat-tab", "mat-step"):
            label = attrs.get("label")
            kind = name.removeprefix("mat-")
            return f"{kind} '{self._tokens.resolved(label)}'" if label else kind
        if name in ("table", "mat-table") or "mat-table" in attrs:
            return "table"
        if name in ("nav", "mat-toolbar", "mat-sidenav", "aside"):
            return {"nav": "navigation", "mat-toolbar": "toolbar"}.get(name, "sidebar")
        if name == "mat-menu":
            return "menu"
        return None

    def _heading_before(self, tag: Tag) -> str | None:
        heading = self._previous_heading.get(id(tag))
        return self._label(heading) if heading is not None else None

    def _cached_container(self, tag: Tag) -> str | None:
        key = id(tag)
        if key not in self._containers:
            self._containers[key] = self._container(tag)
        return self._containers[key]

    # -- position of one usage ---------------------------------------------

    @staticmethod
    def _element_kind(tag: Tag) -> tuple[str, Tag]:
        """The strong kind of the tag or a close ancestor, else the tag's weak kind."""
        current: Tag | None = tag
        for _ in range(4):
            if current is None or not current.name:
                break
            name = current.name.casefold()
            attrs = _attributes(current)
            # Attribute markers first: <button mat-menu-item> is a menu item.
            marker = next((a for a in _STRONG_ATTRIBUTES if a in attrs), None)
            if marker is not None:
                return _STRONG_ATTRIBUTES[marker], current
            if name in _STRONG_KINDS:
                return _STRONG_KINDS[name], current
            if name == "input" and attrs.get("type", "").casefold() in ("submit", "button"):
                return "button", current
            current = current.parent
        name = (tag.name or "").casefold()
        return _WEAK_KINDS.get(name, "text"), tag

    def _position(self, tag: Tag, attribute: str | None) -> str:
        kind, anchor = self._element_kind(tag)
        if attribute is not None:
            normalized = _normalized_attribute(attribute)
            if normalized == "label":
                kind = f"{kind} label"
            elif normalized == "value":
                kind = kind if kind == "button" else "value"
            else:
                kind = _ATTRIBUTE_KINDS.get(normalized, normalized)
        containers: list[str] = []
        parent = anchor.parent
        while parent is not None and len(containers) < _MAX_CONTAINERS:
            if isinstance(parent, Tag) and parent.name and parent.name != "[document]":
                described = self._cached_container(parent)
                if described:
                    containers.append(described)
            parent = parent.parent
        position = kind + "".join(f" in {c}" for c in containers)
        if kind not in ("heading", "card title", "dialog title", "fieldset legend"):
            heading = self._heading_before(anchor)
            if heading:
                position += f" under heading '{heading}'"
        return position

    # -- walking the template ------------------------------------------------

    def _literal(self, text: str) -> str | None:
        text = clean(_TOKEN_RE.sub(" ", text))
        if (
            not text
            or len(text) > _MAX_TEXT
            or _CODE_TEXT.search(text)
            or not _HAS_LETTER.search(text)
        ):
            return None
        return text

    def _skipped(self, node: Tag | NavigableString) -> bool:
        parent = node.parent
        while parent is not None:
            if (parent.name or "").casefold() in _SKIPPED_PARENTS:
                return True
            parent = parent.parent
        return False

    def _element_usages(self, tag: Tag) -> Iterator[Usage]:
        attrs = _attributes(tag)
        for name, value in attrs.items():
            for kind, key in self._tokens.tokens_in(value):
                yield Usage(kind, key, self._position(tag, name))
            normalized = _normalized_attribute(name)
            bound = name.startswith(("[", "("))
            if normalized in _TEXT_ATTRIBUTES and not bound:
                literal = self._literal(value)
                if literal:
                    yield Usage("text", literal, self._position(tag, name))
        if tag.name.casefold() == "input" and attrs.get("type", "").casefold() in (
            "submit", "button"
        ):
            literal = self._literal(attrs.get("value", ""))
            if literal:
                yield Usage("text", literal, self._position(tag, "value"))
        attribute_keys = list(self._attribute_keys(tag, attrs))
        for kind, key, attribute in attribute_keys:
            yield Usage(kind, key, self._position(tag, attribute))

        # Literal label text: only for elements that are labels of some kind,
        # not every paragraph or table cell, and not when the element's text
        # is itself a key (<button translate>invoice.send</button>).
        element_kind, _ = self._element_kind(tag)
        if element_kind in _WEAK_KIND_NAMES or any(a is None for _, _, a in attribute_keys):
            return
        own = " ".join(
            str(child) for child in tag.children
            if isinstance(child, NavigableString) and not isinstance(child, PreformattedString)
        )
        literal = self._literal(own)
        if literal:
            yield Usage("text", literal, self._position(tag, None))

    def usages(self) -> list[Usage]:
        found: list[Usage] = []
        for node in self._soup.descendants:
            if isinstance(node, Tag):
                if not self._skipped(node) and node.name.casefold() not in _SKIPPED_PARENTS:
                    found.extend(self._element_usages(node))
            elif (
                isinstance(node, NavigableString)
                and not isinstance(node, Comment | PreformattedString)
                and not self._skipped(node)
            ):
                parent = node.parent
                for kind, key in self._tokens.tokens_in(str(node)):
                    host = parent if isinstance(parent, Tag) and parent.name != "[document]" else None
                    found.append(Usage(
                        kind, key, self._position(host, None) if host is not None else "text"
                    ))
        return found


def usage_facts(component: str, usages: Iterable[Usage], provenance: Provenance) -> list[FactCandidate]:
    grouped: dict[tuple[UsageKind, str], list[str]] = {}
    for usage in usages:
        positions = grouped.setdefault((usage.kind, usage.key), [])
        if usage.position not in positions:
            positions.append(usage.position)

    facts: list[FactCandidate | None] = []
    for (kind, key), positions in grouped.items():
        where = "; ".join(positions[:_MAX_POSITIONS])
        if kind == "key":
            facts.append(make_fact(
                component, f"shows label [{key}]", f"{key} ({where})", provenance, object_ref=key
            ))
            facts.append(make_fact(
                key, f"shown in [{component}]", where, provenance, object_ref=component
            ))
        elif kind == "property":
            facts.append(make_fact(
                component, f"shows property label [{key}]", f"{key} ({where})", provenance
            ))
        else:
            facts.append(make_fact(component, f"shows text [{key}]", f"{key} ({where})", provenance))
    return [f for f in facts if f is not None]


def pascal_case(text: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in re.split(r"[-_.\s]+", text) if part)
