from .angular import AngularTemplateParser
from .base import ArtifactParser
from .csproj import CsprojParser
from .document import DocumentParser
from .html import HtmlParser
from .i18n_json import TranslationJsonParser
from .razor import DEFAULT_RESOURCE_CLASSES, RazorViewParser
from .resx import ResxParser
from .source import TreeSitterSourceParser
from .work_item import WorkItemParser


def default_parsers(
    resource_classes: tuple[str, ...] = DEFAULT_RESOURCE_CLASSES,
) -> list[ArtifactParser]:
    """Every parser, in the order ExtractionService must try them (first match wins).

    Deterministic parsers (no LLM) come first. Order matters for .html:
    AngularTemplateParser claims Angular templates before HtmlParser, which
    keeps sending any other HTML to the LLM.
    """
    return [
        ResxParser(),
        TranslationJsonParser(),
        CsprojParser(),
        RazorViewParser(resource_classes),
        AngularTemplateParser(),
        TreeSitterSourceParser(),
        HtmlParser(),
        DocumentParser(),
        WorkItemParser(),
    ]


__all__ = [
    "AngularTemplateParser",
    "ArtifactParser",
    "CsprojParser",
    "DocumentParser",
    "HtmlParser",
    "RazorViewParser",
    "ResxParser",
    "TranslationJsonParser",
    "TreeSitterSourceParser",
    "WorkItemParser",
    "default_parsers",
]
