from unittest.mock import AsyncMock

import pytest

from know_your_project.ingestion.exclusions import DEFAULT_EXCLUDED_PATTERNS, is_excluded
from know_your_project.ingestion.models import GitFile
from know_your_project.ingestion.reconciliation import ReconciliationService


@pytest.mark.parametrize("path", [
    "/web/node_modules/@angular/core/index.js",
    "/web/node_modules/@types/node/index.d.ts",
    "/Web/Sample.Web/wwwroot/lib/jquery/dist/jquery.js",
    "/Web/Sample.Web/wwwroot/vendor/chart.js",
    "/web/dist/main.js",
    "/Web/Sample.Web/bin/Debug/net8.0/Sample.Web.xml",
    "/Web/Sample.Web/obj/project.assets.json",
    "/Web/Scripts/typings/jquery/jquery.d.ts",
    "/Web/Service References/Billing/Reference.cs",
    "/web/src/assets/app.min.js",
    "/web/src/assets/APP.MIN.CSS",
    "/web/src/assets/app.js.map",
    "/web/src/assets/pdfjs/cmaps/78-H.bcmap",
    "/web/src/assets/app.bundle.js",
    "/Core/Resources/Common.Designer.cs",
    "/Web/Obj/Views/Home.g.cs",
    "/web/package-lock.json",
    "\\Web\\node_modules\\x.js",
])
def test_vendored_and_generated_paths_are_excluded(path: str) -> None:
    assert is_excluded(path)


@pytest.mark.parametrize("path", [
    "/web/src/app/invoice/invoice.component.ts",
    "/web/src/typings.d.ts",
    "/web/libs/invoice/src/lib/invoice.service.ts",
    "/Web/Views/Vendor/Index.cshtml",
    "/Web/Sample.Web/wwwroot/js/site.js",
    "/Core/Resources/Common.resx",
    "/web/src/app/binder/binder.component.ts",
    "/web/src/app/distribution/distribution.component.ts",
])
def test_own_code_is_kept(path: str) -> None:
    assert not is_excluded(path)


def test_extra_patterns_extend_the_defaults() -> None:
    patterns = (*DEFAULT_EXCLUDED_PATTERNS, "**/legacy/**", "*.spec.ts", "/web/e2e/*")
    assert is_excluded("/web/src/legacy/old.ts", patterns)
    assert is_excluded("/web/src/app/a.spec.ts", patterns)
    assert is_excluded("/web/e2e/login.ts", patterns)
    assert not is_excluded("/src/web/e2e/login.ts", patterns)  # anchored at the root
    assert is_excluded("/web/node_modules/x.js", patterns)
    assert not is_excluded("/web/node_modules/x.js", ["*.spec.ts"])  # replacing, not extending


async def test_collection_skips_excluded_and_unsupported_files_without_downloading() -> None:
    client = AsyncMock()
    client.list_files.return_value = [
        GitFile(path=path, object_id=f"{index:040d}")
        for index, path in enumerate([
            "/web/src/app/invoice/invoice.component.html",
            "/web/src/app/invoice/invoice.component.ts",
            "/web/src/assets/i18n/nb.json",
            "/web/package.json",
            "/web/angular.json",
            "/web/node_modules/lib/index.js",
            "/web/src/assets/app.min.js",
            "/Core/Resources/Common.nb-NO.resx",
            "/Core/Resources/Common.Designer.cs",
            "/Web/Views/Invoice/Send.cshtml",
            "/Web/Web.csproj",
            "/web/src/styles.scss",
            "/web/src/legacy/old.ts",
        ])
    ]
    svc = ReconciliationService(
        client=client, checkpoints=AsyncMock(), pipeline=AsyncMock(),
        excluded_patterns=(*DEFAULT_EXCLUDED_PATTERNS, "legacy/"),
    )

    pending = await svc.collect_full_artifacts("p", "r", "b" * 40)

    client.file_text.assert_not_awaited()
    assert [str(p.artifact_id).removeprefix("git:r:") for p in pending] == [
        "/web/src/app/invoice/invoice.component.html",
        "/web/src/app/invoice/invoice.component.ts",
        "/web/src/assets/i18n/nb.json",
        "/Core/Resources/Common.nb-NO.resx",
        "/Web/Views/Invoice/Send.cshtml",
        "/Web/Web.csproj",
    ]


async def test_default_exclusions_apply_without_constructor_arguments() -> None:
    client = AsyncMock()
    client.list_files.return_value = [
        GitFile(path="/web/node_modules/lib/index.js", object_id="1" * 40),
        GitFile(path="/web/src/main.ts", object_id="2" * 40),
    ]
    svc = ReconciliationService(client=client, checkpoints=AsyncMock(), pipeline=AsyncMock())
    pending = await svc.collect_full_artifacts("p", "r", "b" * 40)
    assert [str(p.artifact_id) for p in pending] == ["git:r:/web/src/main.ts"]
