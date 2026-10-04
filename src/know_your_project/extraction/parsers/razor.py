"""ASP.NET Razor views (.cshtml) -> UI position facts for labels, no LLM."""

import re
from collections.abc import Iterable, Iterator

from bs4 import Tag

from know_your_project.domain.artifacts import SourceArtifact
from know_your_project.extraction.models import DeterministicFacts

from ._common import file_name, git_provenance, split_path
from .ui import TemplateScanner, Tokenizer, UsageKind, usage_facts

RAZOR_SUFFIX = ".cshtml"
# Strongly typed resource classes a view may reference without the
# "Resources." namespace prefix (@Common.Save). The class name is the resx
# file name, so these keys line up with ResxParser's "Common.Save".
DEFAULT_RESOURCE_CLASSES: tuple[str, ...] = ("Common",)
# Members of a generated resource class that are not resource keys.
_RESOURCE_MEMBERS = frozenset({"ResourceManager", "Culture"})

_COMMENT = re.compile(r"@\*.*?\*@", re.DOTALL)
# @Localizer["Save"], @SharedLocalizer["Save", arg], Localizer.GetString("Save")
_LOCALIZER = re.compile(
    r"""@?\b\w*Localizer\s*(?:\[\s*"([^"\n]{1,200})"[^\]\n]*\]"""
    r"""|\.GetString\(\s*"([^"\n]{1,200})"[^)\n]*\))"""
)
# @Resources.Common.Save, @Bravo.Core.Resources.Common.Save
_RESOURCES = re.compile(r"@?\b(?:[A-Za-z_]\w*\.)*?Resources\.([A-Za-z_]\w*)\.([A-Za-z_]\w*)\b")
# @Html.DisplayNameFor(m => m.Amount), @Html.LabelFor(model => model.Customer.Name)
_PROPERTY_LABEL = re.compile(
    r"@?\bHtml\.(?:DisplayNameFor|LabelFor|DisplayName)\(\s*(?:\w+\s*=>\s*)?([\w.\[\]\"]+)\s*[,)]"
)


def is_razor_path(path: str) -> bool:
    return path.casefold().endswith(RAZOR_SUFFIX)


def view_name(path: str) -> str:
    """"Views/Invoice/Send.cshtml" -> "Invoice/Send view"; Razor Pages -> "... page"."""
    parts = split_path(path)
    stem = file_name(path)[: -len(RAZOR_SUFFIX)]
    lowered = [p.casefold() for p in parts[:-1]]
    for marker, suffix in (("views", "view"), ("pages", "page")):
        if marker in lowered:
            index = len(lowered) - 1 - lowered[::-1].index(marker)
            area = (
                [parts[lowered.index("areas") + 1]]
                if "areas" in lowered[:index] and lowered.index("areas") + 1 < index
                else []
            )
            return "/".join([*area, *parts[index + 1:-1], stem]) + f" {suffix}"
    parent = parts[-2] if len(parts) > 1 else ""
    return (f"{parent}/{stem}" if parent else stem) + " view"


def _last_member(expression: str) -> str | None:
    names = re.findall(r"[A-Za-z_]\w*", expression)
    return names[-1] if names else None


def _attribute_keys(tag: Tag, attrs: dict[str, str]) -> Iterator[tuple[UsageKind, str, str | None]]:
    # <label asp-for="Amount"> renders the model property's display name.
    if (tag.name or "").casefold() == "label" and attrs.get("asp-for"):
        member = _last_member(attrs["asp-for"])
        if member:
            yield "property", member, None


class RazorViewParser:
    def __init__(self, resource_classes: Iterable[str] = DEFAULT_RESOURCE_CLASSES) -> None:
        names = sorted({re.escape(c) for c in resource_classes if c})
        self._bare_resource = (
            re.compile(rf"@?(?<![\w.])({'|'.join(names)})\.([A-Za-z_]\w*)\b") if names else None
        )

    def supports(self, artifact: SourceArtifact) -> bool:
        return bool(artifact.path and is_razor_path(artifact.path))

    @staticmethod
    def _resource_key(match: re.Match[str]) -> str | None:
        if match.group(2) in _RESOURCE_MEMBERS:
            return None
        return f"{match.group(1)}.{match.group(2)}"

    def parse(self, artifact: SourceArtifact) -> DeterministicFacts:
        if artifact.path is None:
            raise ValueError("view path required")
        tokens = Tokenizer()
        markup = _COMMENT.sub("", artifact.content)
        markup = tokens.replace(_LOCALIZER, markup, lambda m: m.group(1) or m.group(2))
        markup = tokens.replace(_RESOURCES, markup, self._resource_key)
        if self._bare_resource is not None:
            markup = tokens.replace(self._bare_resource, markup, self._resource_key)
        markup = tokens.replace(
            _PROPERTY_LABEL, markup, lambda m: _last_member(m.group(1)), kind="property"
        )
        usages = TemplateScanner(markup, tokens, _attribute_keys).usages()
        return DeterministicFacts(
            facts=usage_facts(view_name(artifact.path), usages, git_provenance(artifact))
        )
