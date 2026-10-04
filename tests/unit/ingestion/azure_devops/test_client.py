import httpx
import pytest
import respx

from know_your_project.ingestion.azure_devops import client as client_module
from know_your_project.ingestion.azure_devops.client import (
    AzureDevOpsClient,
    DocumentTooLargeError,
    ForeignAttachmentError,
)


@respx.mock
async def test_list_refs() -> None:
    respx.get("https://dev.azure.com/acme/P/_apis/git/repositories/r/refs").mock(
        return_value=httpx.Response(200, json={"value": [
            {"name": "refs/heads/main", "objectId": "a" * 40}
        ]})
    )
    client = AzureDevOpsClient(base_url="https://dev.azure.com/acme", project="P", token="t")
    refs = await client.list_refs("r")
    await client.aclose()
    assert refs[0].object_id == "a" * 40


@respx.mock
async def test_list_refs_resolves_annotated_tags_to_their_commit() -> None:
    """An annotated tag's objectId is the tag object, not a commit; the
    commit it points at is only exposed as peeledObjectId with peelTags."""
    route = respx.get("https://dev.azure.com/acme/P/_apis/git/repositories/r/refs").mock(
        return_value=httpx.Response(200, json={"value": [
            {"name": "refs/tags/v1", "objectId": "t" * 40, "peeledObjectId": "c" * 40},
            {"name": "refs/tags/v2", "objectId": "d" * 40},
        ]})
    )
    client = AzureDevOpsClient(base_url="https://dev.azure.com/acme", project="P", token="t")
    refs = await client.list_refs("r")
    await client.aclose()

    assert route.calls.last.request.url.params["peelTags"] == "true"
    assert [r.object_id for r in refs] == ["c" * 40, "d" * 40]


@respx.mock
async def test_get_ref_returns_exact_match_resolved_to_commit() -> None:
    route = respx.get("https://dev.azure.com/acme/P/_apis/git/repositories/r/refs").mock(
        # `filter` is a prefix match, so a longer sibling tag comes back too.
        return_value=httpx.Response(200, json={"value": [
            {"name": "refs/tags/1.00", "objectId": "t" * 40, "peeledObjectId": "c" * 40},
            {"name": "refs/tags/1.0", "objectId": "t" * 40, "peeledObjectId": "e" * 40},
        ]})
    )
    client = AzureDevOpsClient(base_url="https://dev.azure.com/acme", project="P", token="t")
    ref = await client.get_ref("r", "refs/tags/1.0")
    await client.aclose()

    sent = route.calls.last.request.url.params
    assert sent["filter"] == "tags/1.0"
    assert sent["peelTags"] == "true"
    assert ref is not None and ref.object_id == "e" * 40


@respx.mock
async def test_get_ref_returns_none_for_missing_ref() -> None:
    respx.get("https://dev.azure.com/acme/P/_apis/git/repositories/r/refs").mock(
        return_value=httpx.Response(200, json={"value": []})
    )
    client = AzureDevOpsClient(base_url="https://dev.azure.com/acme", project="P", token="t")
    ref = await client.get_ref("r", "refs/tags/gone")
    await client.aclose()
    assert ref is None


@respx.mock
async def test_file_text_requests_commit_version_type_and_text_format() -> None:
    route = respx.get(
        "https://dev.azure.com/acme/P/_apis/git/repositories/r/items"
    ).mock(return_value=httpx.Response(200, text="public class Foo {}"))
    client = AzureDevOpsClient(base_url="https://dev.azure.com/acme", project="P", token="t")

    content = await client.file_text("r", "/src/Foo.cs", "a" * 40)
    await client.aclose()

    assert content == "public class Foo {}"
    sent = route.calls.last.request.url.params
    assert sent["versionDescriptor.version"] == "a" * 40
    assert sent["versionDescriptor.versionType"] == "commit"
    assert sent["$format"] == "text"
    assert sent["includeContent"] == "true"


@respx.mock
async def test_file_bytes_requests_octet_stream() -> None:
    route = respx.get(
        "https://dev.azure.com/acme/P/_apis/git/repositories/r/items"
    ).mock(return_value=httpx.Response(200, content=b"\x89PNG"))
    client = AzureDevOpsClient(base_url="https://dev.azure.com/acme", project="P", token="t")

    data = await client.file_bytes("r", "/img/a.png", "a" * 40)
    await client.aclose()

    assert data == b"\x89PNG"
    sent = route.calls.last.request.url.params
    assert sent["$format"] == "octetStream"
    assert sent["path"] == "/img/a.png"
    assert sent["versionDescriptor.version"] == "a" * 40
    assert sent["versionDescriptor.versionType"] == "commit"
    assert sent["includeContent"] == "true"


@respx.mock
async def test_file_bytes_rejects_oversized_content() -> None:
    async def body():  # streamed, so there is no Content-Length to reject early
        yield b"0123456789"

    respx.get("https://dev.azure.com/acme/P/_apis/git/repositories/r/items").mock(
        return_value=httpx.Response(200, content=body())
    )
    client = AzureDevOpsClient(
        base_url="https://dev.azure.com/acme", project="P", token="t", max_download_bytes=4
    )

    with pytest.raises(DocumentTooLargeError):
        await client.file_bytes("r", "/big.xlsx", "a" * 40)
    await client.aclose()


@respx.mock
async def test_file_bytes_rejects_oversized_content_length_before_reading() -> None:
    respx.get("https://dev.azure.com/acme/P/_apis/git/repositories/r/items").mock(
        return_value=httpx.Response(200, content=b"0123456789", headers={"Content-Length": "10"})
    )
    client = AzureDevOpsClient(
        base_url="https://dev.azure.com/acme", project="P", token="t", max_download_bytes=4
    )

    with pytest.raises(DocumentTooLargeError):
        await client.file_bytes("r", "/big.xlsx", "a" * 40)
    await client.aclose()


async def test_client_reuses_one_http_transport(monkeypatch) -> None:
    created = []

    class Response:
        def raise_for_status(self) -> None:
            pass

        def json(self):
            return {"value": []}

    class FakeClient:
        def __init__(self, **kwargs):
            created.append(kwargs)

        async def get(self, *args, **kwargs):
            return Response()

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(client_module.httpx, "AsyncClient", FakeClient)
    client = AzureDevOpsClient(base_url="https://dev.azure.com/acme", project="P", token="t")
    await client.list_refs("r")
    await client.list_refs("r")
    await client.aclose()
    assert len(created) == 1


@respx.mock
async def test_changed_files_diffs_commits_and_returns_blob_ids() -> None:
    """Without explicit version types Azure DevOps reads the shas as branch
    names and 404s, which broke every incremental sync."""
    route = respx.get("https://dev.azure.com/acme/P/_apis/git/repositories/r/diffs/commits").mock(
        return_value=httpx.Response(200, json={"changes": [
            {"changeType": "edit", "item": {"path": "/a.cs", "objectId": "1" * 40}},
            {"changeType": "delete", "item": {"path": "/b.cs"}},
        ]})
    )
    client = AzureDevOpsClient(base_url="https://dev.azure.com/acme", project="P", token="t")
    changes = await client.changed_files("r", "a" * 40, "b" * 40)
    await client.aclose()

    sent = route.calls.last.request.url.params
    assert sent["baseVersionType"] == "commit"
    assert sent["targetVersionType"] == "commit"
    assert [(c.path, c.object_id) for c in changes] == [("/a.cs", "1" * 40), ("/b.cs", None)]


@respx.mock
async def test_list_files_returns_blob_ids_and_skips_folders() -> None:
    respx.get("https://dev.azure.com/acme/P/_apis/git/repositories/r/items").mock(
        return_value=httpx.Response(200, json={"value": [
            {"path": "/", "isFolder": True, "objectId": "f" * 40},
            {"path": "/a.cs", "objectId": "1" * 40},
        ]})
    )
    client = AzureDevOpsClient(base_url="https://dev.azure.com/acme", project="P", token="t")
    files = await client.list_files("r", "a" * 40)
    await client.aclose()
    assert [(f.path, f.object_id) for f in files] == [("/a.cs", "1" * 40)]


@respx.mock
async def test_changed_files_pages_through_every_change(monkeypatch) -> None:
    """Azure DevOps returns only 100 changes per call by default (verified:
    100 of 2061 between two Bravo tags), so a large diff must be paged."""
    monkeypatch.setattr(client_module, "_DIFF_PAGE_SIZE", 2)

    def page(*paths: str) -> httpx.Response:
        return httpx.Response(200, json={"changes": [
            {"changeType": "edit", "item": {"path": p, "objectId": "1" * 40}} for p in paths
        ]})

    folder = {"changeType": "edit", "item": {"path": "/Weird.cs", "isFolder": True}}
    first = page("/a.cs")
    first_body = {"changes": [folder, *httpx.Response.json(first)["changes"]]}
    route = respx.get("https://dev.azure.com/acme/P/_apis/git/repositories/r/diffs/commits").mock(
        side_effect=[
            httpx.Response(200, json=first_body), page("/c.cs", "/d.cs"), page("/e.cs"),
        ]
    )
    client = AzureDevOpsClient(base_url="https://dev.azure.com/acme", project="P", token="t")
    changes = await client.changed_files("r", "a" * 40, "b" * 40)
    await client.aclose()

    # The folder is dropped even though its name looks like a source file,
    # but still counts toward the $skip offset.
    assert [c.path for c in changes] == ["/a.cs", "/c.cs", "/d.cs", "/e.cs"]
    sent = [(c.request.url.params["$top"], c.request.url.params["$skip"]) for c in route.calls]
    assert sent == [("2", "0"), ("2", "2"), ("2", "4")]


@respx.mock
async def test_work_item_comments_pages_and_skips_deleted() -> None:
    url = "https://dev.azure.com/acme/P/_apis/wit/workItems/42/comments"
    # Registered first: respx matches the first route that fits, so the more
    # specific continuation route must come before the catch-all first page.
    respx.get(url, params={"continuationToken": "t2"}).mock(
        return_value=httpx.Response(200, json={"comments": [{"text": "b"}]})
    )
    first = respx.get(url).mock(
        return_value=httpx.Response(200, json={
            "comments": [{"text": "a"}, {"text": "x", "isDeleted": True}],
            "continuationToken": "t2",
        })
    )
    client = AzureDevOpsClient(base_url="https://dev.azure.com/acme", project="P", token="t")
    comments = await client.work_item_comments(42)
    await client.aclose()

    assert comments == ["a", "b"]
    assert first.calls.last.request.url.params["api-version"] == "7.1-preview.4"


_ORG = "https://dev.azure.com/acme"
_GUID = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
_PATH = f"/acme/P/_apis/wit/attachments/{_GUID}"
_URL = f"https://dev.azure.com{_PATH}"


@respx.mock
async def test_attachment_bytes_downloads_from_the_configured_root() -> None:
    route = respx.get(_URL).mock(return_value=httpx.Response(200, content=b"\x89PNG"))
    client = AzureDevOpsClient(base_url=_ORG, project="P", token="t")

    data = await client.attachment_bytes(f"{_URL}?fileName=flow.png&download=true")
    await client.aclose()

    assert data == b"\x89PNG"
    request = route.calls.last.request
    # Built from the client's own root, not from the URL found in the work item:
    # only the file name is taken over, and the api-version is added.
    assert str(request.url) == f"{_URL}?fileName=flow.png&api-version=7.1"
    assert request.headers["Authorization"].startswith("Basic ")


@respx.mock
async def test_attachment_bytes_uses_the_lowercase_guid_whatever_the_url_says() -> None:
    route = respx.get(_URL).mock(return_value=httpx.Response(200, content=b"ok"))
    client = AzureDevOpsClient(base_url=_ORG, project="P", token="t")

    data = await client.attachment_bytes(
        f"HTTPS://DEV.Azure.COM:443/ACME/other-project/_apis/wit/attachments/{_GUID.upper()}/"
    )
    await client.aclose()

    assert data == b"ok"
    assert route.calls.last.request.url.path == _PATH


@respx.mock
@pytest.mark.parametrize(
    "url",
    [
        f"https://evil.example/_apis/wit/attachments/{_GUID}",
        # Look-alike hosts: a prefix match or a "contains" check would accept these.
        f"https://dev.azure.com.evil.example/acme/_apis/wit/attachments/{_GUID}",
        f"https://evildev.azure.com/acme/_apis/wit/attachments/{_GUID}",
        # Userinfo tricks: the part before "@" is not the host that gets the request.
        f"https://dev.azure.com@evil.example/acme/_apis/wit/attachments/{_GUID}",
        f"https://dev.azure.com:secret@evil.example/acme/_apis/wit/attachments/{_GUID}",
        f"https://evil.example@dev.azure.com/acme/_apis/wit/attachments/{_GUID}",
        f"https://dev.azure.com\\@evil.example/acme/_apis/wit/attachments/{_GUID}",
        # Same host on another port is another service.
        f"https://dev.azure.com:8443/acme/_apis/wit/attachments/{_GUID}",
        f"https://dev.azure.com:notaport/acme/_apis/wit/attachments/{_GUID}",
        # Not absolute, or not a URL at all.
        f"/acme/_apis/wit/attachments/{_GUID}",
        f"//evil.example/_apis/wit/attachments/{_GUID}",
        f"evil.example/_apis/wit/attachments/{_GUID}",
        "",
    ],
)
async def test_attachment_bytes_refuses_foreign_host(url: str) -> None:
    route = respx.route().mock(return_value=httpx.Response(200, content=b"secret"))
    client = AzureDevOpsClient(base_url=_ORG, project="P", token="t")

    with pytest.raises(ForeignAttachmentError):
        await client.attachment_bytes(url)
    await client.aclose()

    # Nothing may be sent at all: every request carries the PAT.
    assert not route.called


@respx.mock
@pytest.mark.parametrize(
    "url",
    [
        f"http://dev.azure.com{_PATH}",
        f"ftp://dev.azure.com{_PATH}",
    ],
)
async def test_attachment_bytes_refuses_http(url: str) -> None:
    route = respx.route().mock(return_value=httpx.Response(200, content=b"secret"))
    client = AzureDevOpsClient(base_url=_ORG, project="P", token="t")

    with pytest.raises(ForeignAttachmentError):
        await client.attachment_bytes(url)
    await client.aclose()

    assert not route.called


@respx.mock
@pytest.mark.parametrize(
    "url",
    [
        # httpx normalises "..", so a request sent to this URL would really go to
        # another project's git items endpoint with the PAT.
        ("https://dev.azure.com/acme/_apis/wit/attachments/../../../P2/_apis/git/"
        "repositories/R/items?path=/docs/secret.pdf&fileName=secret.pdf"),
        ("https://dev.azure.com/acme/_apis/wit/attachments/%2e%2e/%2E%2e/%2e%2e/P2/_apis/git/"
        "repositories/R/items?path=/docs/secret.pdf&fileName=secret.pdf"),
        f"https://dev.azure.com/acme/P/_apis/wit/attachments/{_GUID}/../../../../P2/_apis/x",
        f"https://dev.azure.com/acme/P/./_apis/wit/attachments/{_GUID}",
        f"https://dev.azure.com/acme/P%2F..%2FP2/_apis/wit/attachments/{_GUID}",
        f"https://dev.azure.com/acme/P%5C..%5CP2/_apis/wit/attachments/{_GUID}",
        f"https://dev.azure.com/acme/P\\..\\P2/_apis/wit/attachments/{_GUID}",
        # Another organisation on the same host.
        f"https://dev.azure.com/otherorg/_apis/wit/attachments/{_GUID}",
        f"https://dev.azure.com/acmeevil/P/_apis/wit/attachments/{_GUID}",
        # Not an attachment id: a path, a short id, or a GUID in a lax format.
        "https://dev.azure.com/acme/P/_apis/wit/attachments/items",
        "https://dev.azure.com/acme/P/_apis/wit/attachments/",
        f"https://dev.azure.com/acme/P/_apis/wit/attachments/{{{_GUID}}}",
        f"https://dev.azure.com/acme/P/_apis/wit/attachments/{_GUID.replace('-', '')}",
        f"https://dev.azure.com/acme/P/_apis/wit/attachments/{_GUID}/extra",
        f"https://dev.azure.com/acme/P/_apis/wit/attachments/{_GUID}%2Fextra",
        f"https://dev.azure.com/acme/P/_apis/git/repositories/R/items/{_GUID}",
    ],
)
async def test_attachment_bytes_refuses_urls_that_are_not_an_organisation_attachment(
    url: str,
) -> None:
    route = respx.route().mock(return_value=httpx.Response(200, content=b"secret"))
    client = AzureDevOpsClient(base_url=_ORG, project="P", token="t")

    with pytest.raises(ForeignAttachmentError):
        await client.attachment_bytes(url)
    await client.aclose()

    assert not route.called


@respx.mock
async def test_attachment_bytes_accepts_any_path_prefix_when_base_url_has_no_path() -> None:
    # An on-prem server root has no organisation segment to compare, so only the
    # host is pinned; the request still goes to the configured root.
    route = respx.get(f"https://tfs.corp/P/_apis/wit/attachments/{_GUID}").mock(
        return_value=httpx.Response(200, content=b"ok")
    )
    client = AzureDevOpsClient(base_url="https://tfs.corp", project="P", token="t")

    data = await client.attachment_bytes(
        f"https://tfs.corp/anything/_apis/wit/attachments/{_GUID}"
    )
    await client.aclose()

    assert data == b"ok"
    assert route.called


@respx.mock
async def test_attachment_bytes_does_not_follow_redirects() -> None:
    elsewhere = respx.get("https://evil.example/steal").mock(
        return_value=httpx.Response(200, content=b"secret")
    )
    respx.get(_URL).mock(
        return_value=httpx.Response(302, headers={"Location": "https://evil.example/steal"})
    )
    client = AzureDevOpsClient(base_url=_ORG, project="P", token="t")

    with pytest.raises(httpx.HTTPStatusError):
        await client.attachment_bytes(_URL)
    await client.aclose()

    assert not elsewhere.called


@respx.mock
async def test_attachment_bytes_rejects_a_non_200_success_such_as_a_sign_in_page() -> None:
    respx.get(_URL).mock(
        return_value=httpx.Response(203, content=b"<html>Sign in</html>")
    )
    client = AzureDevOpsClient(base_url=_ORG, project="P", token="t")

    with pytest.raises(httpx.HTTPStatusError):
        await client.attachment_bytes(_URL)
    await client.aclose()


@respx.mock
async def test_attachment_bytes_rejects_oversized_content() -> None:
    respx.get(_URL).mock(
        return_value=httpx.Response(200, content=b"0123456789", headers={"Content-Length": "10"})
    )
    client = AzureDevOpsClient(base_url=_ORG, project="P", token="t", max_download_bytes=4)

    with pytest.raises(DocumentTooLargeError):
        await client.attachment_bytes(_URL)
    await client.aclose()


@respx.mock
async def test_work_item_comments_skips_comments_without_text() -> None:
    respx.get("https://dev.azure.com/acme/P/_apis/wit/workItems/42/comments").mock(
        return_value=httpx.Response(200, json={"comments": [
            {"text": "a"}, {"id": 2}, {"text": None}, {"text": ""}, {"text": "b"},
        ]})
    )
    client = AzureDevOpsClient(base_url=_ORG, project="P", token="t")
    comments = await client.work_item_comments(42)
    await client.aclose()

    assert comments == ["a", "b"]
