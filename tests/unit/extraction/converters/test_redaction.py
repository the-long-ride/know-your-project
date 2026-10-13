import pytest

from know_your_project.extraction.converters import Redactor, redact

_JWT = (
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
)
_PRIVATE_KEY = (
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\nabc123\n-----END RSA PRIVATE KEY-----"
)


def test_redact_masks_contact_details_and_national_ids() -> None:
    text = "mail ola@example.no, call +47 912 34 567, id 01010112345, se 900101-1234"
    assert redact(text) == "mail [email], call [phone], id [national-id], se [national-id]"


def test_redact_keeps_dates_versions_and_amounts() -> None:
    text = "2026-10-05 v3.244.0 total 1 250 000"
    assert redact(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("password=Hunter2xyz", "password=[secret]"),
        ('{"apiKey": "abcdEFGH1234"}', '{"apiKey": "[secret]"}'),
        ("Server=db;User=sa;Password=S3cr3tPwd;", "Server=db;User=sa;Password=[secret];"),
        ("AccountKey=dGVzdGtleXRlc3RrZXk=", "AccountKey=[secret]"),
        ("Authorization: Bearer abcdefghijklmnop1234", "Authorization: Bearer [secret]"),
        (f"jwt {_JWT}", "jwt [secret]"),
        ("key AKIAIOSFODNN7EXAMPLE", "key [secret]"),
        ("gh ghp_" + "a1B2c3D4e5" * 4, "gh [secret]"),
        (f"before\n{_PRIVATE_KEY}\nafter", "before\n[secret]\nafter"),
        ("pat " + "abcdefghij234567" * 3 + "abcd", "pat [secret]"),
    ],
)
def test_secrets_are_masked(text: str, expected: str) -> None:
    assert redact(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Enter your password",
        "Token expired",
        "The secret ingredient",
        "password policy: 8 chars",
        "api key rotation happens yearly",
    ],
)
def test_ordinary_text_about_secrets_is_kept(text: str) -> None:
    assert redact(text) == text


def test_secrets_can_be_kept_while_user_info_is_masked() -> None:
    redactor = Redactor(mask_secrets=False)
    assert redactor("password=Hunter2xyz mail ola@example.no") == (
        "password=Hunter2xyz mail [email]"
    )


def test_user_info_can_be_kept_while_secrets_are_masked() -> None:
    redactor = Redactor(mask_user_info=False)
    assert redactor("password=Hunter2xyz mail ola@example.no") == (
        "password=[secret] mail ola@example.no"
    )


def test_nothing_is_masked_when_both_are_allowed() -> None:
    text = "password=Hunter2xyz mail ola@example.no"
    assert Redactor(mask_secrets=False, mask_user_info=False)(text) == text
