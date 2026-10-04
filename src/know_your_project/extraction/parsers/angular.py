"""Angular (and AngularJS) HTML templates -> UI position facts for labels, no LLM.

Claims only templates that look like Angular; plain HTML (mockups, static
pages) is left to HtmlParser and the LLM, as before.
"""

import re
from collections.abc import Iterator

from bs4 import Tag

from know_your_project.domain.artifacts import SourceArtifact
from know_your_project.extraction.models import DeterministicFacts

from ._common import file_name, git_provenance, split_path
from .ui import TemplateScanner, Tokenizer, UsageKind, pascal_case, usage_facts

_HTML_SUFFIXES = (".html", ".htm")
_ANGULAR_MARKERS = re.compile(
    r"\|\s*(?:translate|transloco)\b"  # translate pipe
    r"|\[translate\]|\stranslate[\s=>]|\si18n(?:-[\w-]+)?\s*="  # translate / i18n attributes
    r"|\*ng[A-Z]\w*|\[\(?[\w.]+\)?\]\s*=|\(\w+\)\s*=|\sng-[a-z]+[\s=]"  # bindings, AngularJS
    r"|@(?:if|for|switch|defer)\s*[({]|<ng-|<mat-|\sformControlName\s*="
)
# 'invoice.send' | translate  (also inside attribute values, with params)
_PIPE = re.compile(r"""(['"])([^'"{}|<>\n]{1,200})\1\s*\|\s*(?:translate|transloco)\b""")
# Transloco structural directive: *transloco="let t" ... t('invoice.send')
_TRANSLOCO_CALL = re.compile(r"""\bt\(\s*(['"])([^'"\n]{1,200})\1""")
_I18N_ID = re.compile(r"@@([\w.\-:]+)")
_QUOTED = re.compile(r"""^\s*(['"])(.+)\1\s*$""")
# HTML's own global translate attribute, not ngx-translate's directive.
_HTML_TRANSLATE_VALUES = frozenset({"yes", "no"})


def component_name(path: str) -> str:
    """"invoice-send.component.html" -> "InvoiceSendComponent"; "list.html" -> "invoice/list template"."""
    name = file_name(path)
    stem = name.rsplit(".", 1)[0]
    base, _, suffix = stem.rpartition(".")
    if base:
        return pascal_case(base) + pascal_case(suffix)
    parts = split_path(path)
    parent = parts[-2] if len(parts) > 1 else ""
    return f"{parent}/{stem} template" if parent else f"{stem} template"


def _attribute_keys(tag: Tag, attrs: dict[str, str]) -> Iterator[tuple[UsageKind, str, str | None]]:
    for name, value in attrs.items():
        if name == "translate":
            key = value.strip() or tag.get_text(" ", strip=True)
            if key and key.casefold() not in _HTML_TRANSLATE_VALUES and " " not in key:
                yield "key", key, None
        elif name == "[translate]":
            quoted = _QUOTED.match(value)
            if quoted:
                yield "key", quoted.group(2).strip(), None
        elif name == "i18n" or name.startswith("i18n-"):
            match = _I18N_ID.search(value)
            if match:
                yield "key", match.group(1), None if name == "i18n" else name.removeprefix("i18n-")


class AngularTemplateParser:
    def supports(self, artifact: SourceArtifact) -> bool:
        path = (artifact.path or "").casefold()
        if not path.endswith(_HTML_SUFFIXES):
            return False
        return path.endswith(".component.html") or bool(_ANGULAR_MARKERS.search(artifact.content))

    def parse(self, artifact: SourceArtifact) -> DeterministicFacts:
        if artifact.path is None:
            raise ValueError("template path required")
        tokens = Tokenizer()
        markup = tokens.replace(_PIPE, artifact.content, lambda m: m.group(2))
        if "transloco" in markup:
            markup = tokens.replace(_TRANSLOCO_CALL, markup, lambda m: m.group(2))
        usages = TemplateScanner(markup, tokens, _attribute_keys).usages()
        return DeterministicFacts(
            facts=usage_facts(component_name(artifact.path), usages, git_provenance(artifact))
        )
