from datetime import UTC, datetime

import pytest

from know_your_project.domain.artifacts import SourceArtifact
from know_your_project.domain.ids import ArtifactId, ProjectId
from know_your_project.extraction.parsers.razor import RazorViewParser, view_name

VIEW = """@model SendInvoiceModel
@using Sample.Core.Resources
@inject IViewLocalizer Localizer
@* @Localizer["CommentedOut"] *@
@{
    ViewData["Title"] = Localizer["SendInvoiceTitle"];
}
<div class="modal">
  <h4 class="modal-title">@Localizer["SendInvoice"]</h4>
  <form asp-action="Send" id="sendForm">
    <label asp-for="Amount"></label>
    <input asp-for="Amount" placeholder="@Localizer["AmountHint"]" />
    <table>
      <tr><th>@Html.DisplayNameFor(m => m.Customer.Name)</th></tr>
      <tr><td>@item.Name</td></tr>
    </table>
    <button type="submit">@Resources.Common.Save</button>
    <a href="#" title="@SharedLocalizer["Close", 1]">@Common.Cancel</a>
    <input type="submit" value="Send now" />
    <span>@Common.ResourceManager.GetString(key)</span>
  </form>
</div>
"""


def _artifact(path: str, content: str) -> SourceArtifact:
    return SourceArtifact(
        project_id=ProjectId("p"), artifact_id=ArtifactId(f"git:r:{path}"), kind="source",
        revision="1", content=content, observed_at=datetime.now(UTC), path=path,
    )


def _facts(content: str, parser: RazorViewParser | None = None) -> dict[tuple[str, str], str]:
    parsed = (parser or RazorViewParser()).parse(
        _artifact("/Web/Views/Invoice/Send.cshtml", content)
    )
    return {(f.subject, f.predicate): f.value for f in parsed.facts}


@pytest.mark.parametrize(("path", "name"), [
    ("/Web/Views/Invoice/Send.cshtml", "Invoice/Send view"),
    ("/Web/Views/Shared/_Layout.cshtml", "Shared/_Layout view"),
    ("/Web/Areas/Admin/Views/Users/Index.cshtml", "Admin/Users/Index view"),
    ("/Web/Pages/Invoice/Edit.cshtml", "Invoice/Edit page"),
    ("/Web/Templates/Mail.cshtml", "Templates/Mail view"),
])
def test_view_name_from_path(path: str, name: str) -> None:
    assert view_name(path) == name


def test_localizer_and_resource_keys_with_positions() -> None:
    facts = _facts(VIEW)
    view = "Invoice/Send view"
    in_form = "in form 'sendForm' in dialog 'SendInvoice' under heading 'SendInvoice'"
    assert facts[view, "shows label [SendInvoice]"] == "SendInvoice (heading in dialog 'SendInvoice')"
    assert facts[view, "shows label [AmountHint]"] == f"AmountHint (input placeholder {in_form})"
    # Strongly typed resources use the resx parser's key format.
    assert facts[view, "shows label [Common.Save]"] == f"Common.Save (button {in_form})"
    assert facts[view, "shows label [Common.Cancel]"] == f"Common.Cancel (link {in_form})"
    assert facts[view, "shows label [Close]"] == f"Close (title {in_form})"
    assert facts["Common.Save", "shown in [Invoice/Send view]"] == f"button {in_form}"
    assert (view, "shows label [SendInvoiceTitle]") in facts


def test_model_property_labels_and_literal_texts() -> None:
    facts = _facts(VIEW)
    view = "Invoice/Send view"
    assert facts[view, "shows property label [Amount]"].startswith("Amount (label in form")
    assert facts[view, "shows property label [Name]"].startswith("Name (table header in table")
    assert facts[view, "shows text [Send now]"].startswith("Send now (button in form")


def test_comments_code_and_resource_manager_are_not_labels() -> None:
    predicates = {predicate for _, predicate in _facts(VIEW)}
    assert not any("CommentedOut" in p for p in predicates)
    assert not any("ResourceManager" in p for p in predicates)
    assert not any("item.Name" in p for p in predicates)


def test_bare_resource_classes_are_configurable() -> None:
    parser = RazorViewParser(resource_classes=("Labels",))
    facts = _facts("<button>@Labels.Save</button><a>@Common.Cancel</a>", parser)
    assert ("Invoice/Send view", "shows label [Labels.Save]") in facts
    assert not any("Common.Cancel" in predicate for _, predicate in facts)


def test_supports_only_cshtml() -> None:
    parser = RazorViewParser()
    assert parser.supports(_artifact("/Views/Home/Index.cshtml", ""))
    assert not parser.supports(_artifact("/Views/Home/Index.cs", ""))
