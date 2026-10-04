from datetime import UTC, datetime

import pytest

from know_your_project.domain.artifacts import SourceArtifact
from know_your_project.domain.ids import ArtifactId, ProjectId
from know_your_project.extraction.parsers import default_parsers


def _artifact(kind: str, path: str | None, content: str = "") -> SourceArtifact:
    return SourceArtifact(
        project_id=ProjectId("p"), artifact_id=ArtifactId(f"a:{path}"), kind=kind,
        revision="1", content=content, observed_at=datetime.now(UTC), path=path,
    )


@pytest.mark.parametrize(("kind", "path", "content", "parser"), [
    ("source", "/Core/Resources/Common.nb-NO.resx", "", "ResxParser"),
    ("source", "/web/src/assets/i18n/nb.json", "", "TranslationJsonParser"),
    ("source", "/Web/Web.csproj", "", "CsprojParser"),
    ("source", "/Web/Views/Home/Index.cshtml", "", "RazorViewParser"),
    ("html", "/web/src/app/a/a.component.html", "", "AngularTemplateParser"),
    ("html", "/mockups/retry.html", "<button>Retry</button>", "HtmlParser"),
    ("source", "/Web/HomeController.cs", "", "TreeSitterSourceParser"),
    ("source", "/web/src/app/a/a.component.ts", "", "TreeSitterSourceParser"),
    ("document", "/docs/spec.md", "", "DocumentParser"),
    ("work_item", None, "", "WorkItemParser"),
])
def test_first_matching_parser(kind: str, path: str | None, content: str, parser: str) -> None:
    artifact = _artifact(kind, path, content)
    chosen = next(p for p in default_parsers() if p.supports(artifact))
    assert type(chosen).__name__ == parser
