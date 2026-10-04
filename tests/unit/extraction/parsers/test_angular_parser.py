from datetime import UTC, datetime

import pytest

from know_your_project.domain.artifacts import SourceArtifact
from know_your_project.domain.ids import ArtifactId, ProjectId
from know_your_project.extraction.parsers.angular import AngularTemplateParser, component_name

TEMPLATE = """
<h2>{{ 'invoice.sendTitle' | translate }}</h2>
<form [formGroup]="invoiceForm" (ngSubmit)="send()">
  <mat-form-field>
    <mat-label>{{ 'invoice.recipient' | translate }}</mat-label>
    <input matInput formControlName="recipient"
           [placeholder]="'invoice.recipientHint' | translate">
  </mat-form-field>
  <table mat-table [dataSource]="lines">
    <th mat-header-cell *matHeaderCellDef translate>invoice.amount</th>
  </table>
  <button mat-raised-button type="submit">
    <mat-icon>send</mat-icon> {{ "invoice.send" | translate: { count: lines.length } }}
  </button>
  <button mat-button type="button" [matTooltip]="'common.cancelHint' | translate">Cancel</button>
  <p>{{ 'invoice.send' | translate }}</p>
  <span i18n="Footer text@@invoice.footer">Footer</span>
  <span>{{ dynamicKey | translate }}</span>
</form>
<!-- {{ 'commented.out' | translate }} -->
<mat-menu #menu="matMenu">
  <button mat-menu-item [translate]="'invoice.export'"></button>
</mat-menu>
"""


def _artifact(path: str, content: str) -> SourceArtifact:
    return SourceArtifact(
        project_id=ProjectId("p"), artifact_id=ArtifactId(f"git:r:{path}"), kind="html",
        revision="1", content=content, observed_at=datetime.now(UTC), path=path,
    )


def _facts(content: str) -> dict[tuple[str, str], tuple[str, str | None]]:
    parsed = AngularTemplateParser().parse(
        _artifact("/web/src/app/invoice/invoice-send.component.html", content)
    )
    return {(f.subject, f.predicate): (f.value, f.object_ref) for f in parsed.facts}


@pytest.mark.parametrize(("path", "name"), [
    ("/web/src/app/invoice/invoice.component.html", "InvoiceComponent"),
    ("/web/src/app/invoice/invoice-send.component.html", "InvoiceSendComponent"),
    ("/web/src/app/invoice/send-invoice.dialog.html", "SendInvoiceDialog"),
    ("/web/app/invoice/list.html", "invoice/list template"),
])
def test_component_name_from_path(path: str, name: str) -> None:
    assert component_name(path) == name


def test_label_positions_include_element_form_and_heading() -> None:
    facts = _facts(TEMPLATE)
    component = "InvoiceSendComponent"
    heading = "under heading 'invoice.sendTitle'"
    assert facts[component, "shows label [invoice.recipient]"] == (
        f"invoice.recipient (form field label in form 'invoiceForm' {heading})",
        "invoice.recipient",
    )
    assert facts[component, "shows label [invoice.recipientHint]"][0] == (
        f"invoice.recipientHint (input placeholder in form 'invoiceForm' {heading})"
    )
    assert facts[component, "shows label [invoice.amount]"][0] == (
        f"invoice.amount (table header in table in form 'invoiceForm' {heading})"
    )
    assert facts[component, "shows label [common.cancelHint]"][0].startswith(
        "common.cancelHint (tooltip in form 'invoiceForm'"
    )
    assert facts[component, "shows label [invoice.sendTitle]"][0] == "invoice.sendTitle (heading)"
    assert facts[component, "shows label [invoice.footer]"][0].startswith("invoice.footer (text")
    assert facts[component, "shows label [invoice.export]"][0].startswith(
        "invoice.export (menu item in menu"
    )


def test_every_key_links_back_to_its_component() -> None:
    facts = _facts(TEMPLATE)
    value, object_ref = facts["invoice.recipient", "shown in [InvoiceSendComponent]"]
    assert object_ref == "InvoiceSendComponent"
    assert value.startswith("form field label in form 'invoiceForm'")


def test_a_key_used_twice_is_one_fact_listing_both_positions() -> None:
    value, _ = _facts(TEMPLATE)["InvoiceSendComponent", "shows label [invoice.send]"]
    assert value.startswith("invoice.send (button in form 'invoiceForm'")
    assert "; paragraph in form 'invoiceForm'" in value


def test_literal_label_text_is_recorded_but_not_code_or_icons() -> None:
    facts = _facts(TEMPLATE)
    assert facts["InvoiceSendComponent", "shows text [Cancel]"][0].startswith(
        "Cancel (button in form 'invoiceForm'"
    )
    predicates = {predicate for _, predicate in facts}
    # The key itself is the element's text for translate / i18n directives.
    assert "shows text [invoice.amount]" not in predicates
    assert "shows text [Footer]" not in predicates
    assert "shows text [send]" not in predicates  # <mat-icon> ligature
    assert not any("commented.out" in p or "dynamicKey" in p for p in predicates)


def test_transloco_function_calls() -> None:
    template = '<ng-container *transloco="let t"><h1>{{ t("invoice.title") }}</h1></ng-container>'
    assert ("InvoiceSendComponent", "shows label [invoice.title]") in _facts(template)


def test_claims_angular_templates_but_leaves_plain_html_to_the_llm_parser() -> None:
    parser = AngularTemplateParser()
    assert parser.supports(_artifact("/app/x/x.component.html", "<p>static</p>"))
    assert parser.supports(_artifact("/app/list.html", "<p>{{ 'a.b' | translate }}</p>"))
    assert parser.supports(_artifact("/app/list.html", '<div *ngIf="x">y</div>'))
    assert not parser.supports(_artifact("/mockups/retry.html", "<button>Retry</button>"))
    assert not parser.supports(_artifact("/app/x.component.ts", "@Component({})"))
