from know_your_project.extraction.converters import redact


def test_redact_masks_contact_details_and_national_ids() -> None:
    text = "mail ola@example.no, call +47 912 34 567, id 01010112345, se 900101-1234"
    assert redact(text) == "mail [email], call [phone], id [national-id], se [national-id]"


def test_redact_keeps_dates_versions_and_amounts() -> None:
    text = "2026-10-05 v3.244.0 total 1 250 000"
    assert redact(text) == text
