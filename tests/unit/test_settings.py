import pytest
from pydantic import ValidationError

from know_your_project.infrastructure.logging import audit
from know_your_project.settings import Settings, setting_fields

_VALID_KWARGS: dict[str, object] = {
    "azdo_organization": "https://dev.azure.com/acme",
    "azdo_project": "Project",
    "azdo_token": "a-real-looking-pat-token",
    "azdo_webhook_secret": "a-generated-webhook-secret-value",
    "neo4j_uri": "bolt://neo4j:7687",
    "neo4j_user": "neo4j",
    "neo4j_password": "a-strong-password",
    "local_llm_base_url": "http://llm:11434/v1",
    "local_llm_api_key": "local",
    "local_llm_model": "gpt-oss:20b",
    "local_embedding_model": "embedding",
    "mcp_jwt_jwks_uri": "https://login.example/jwks",
    "mcp_jwt_issuer": "https://login.example/",
    "mcp_jwt_audience": "know-your-project",
}


def test_settings_accept_explicit_self_hosted_configuration() -> None:
    settings = Settings(**_VALID_KWARGS)  # type: ignore[arg-type]
    assert str(settings.local_llm_base_url).startswith("http://llm:11434")


def test_settings_reject_empty_webhook_secret() -> None:
    with pytest.raises(ValidationError):
        Settings(**{**_VALID_KWARGS, "azdo_webhook_secret": ""})  # type: ignore[arg-type]


def test_settings_reject_short_webhook_secret() -> None:
    with pytest.raises(ValidationError):
        Settings(**{**_VALID_KWARGS, "azdo_webhook_secret": "too-short"})  # type: ignore[arg-type]


def test_settings_reject_empty_neo4j_password() -> None:
    with pytest.raises(ValidationError):
        Settings(**{**_VALID_KWARGS, "neo4j_password": ""})  # type: ignore[arg-type]


def test_settings_reject_empty_azdo_token() -> None:
    with pytest.raises(ValidationError):
        Settings(**{**_VALID_KWARGS, "azdo_token": ""})  # type: ignore[arg-type]


def test_credential_and_trust_settings_have_no_defaults() -> None:
    """A shipped default for any of these would either be a shared secret an
    attacker can look up, or would make the service silently trust tokens the
    operator never configured. Asserted against the field metadata rather than
    by constructing Settings, so a developer's own .env cannot mask a
    regression here."""
    must_be_required = (
        "azdo_organization",
        "azdo_project",
        "azdo_token",
        "azdo_webhook_secret",
        "neo4j_password",
        "mcp_jwt_jwks_uri",
        "mcp_jwt_issuer",
        "mcp_jwt_audience",
    )
    for name in must_be_required:
        assert Settings.model_fields[name].is_required(), f"{name} must not have a default"


def test_local_topology_settings_default_to_the_documented_dev_setup() -> None:
    """These would otherwise have to be copied by hand to run the local stack.
    The exact values are asserted because GUIDELINE.md and README.md quote
    them, so a change here has to be a deliberate documentation change too."""
    expected = {
        "neo4j_uri": "bolt://localhost:7687",
        "neo4j_user": "neo4j",
        "local_llm_base_url": "http://localhost:11434/v1",
        "local_llm_api_key": "local",
        "local_llm_model": "gemma4:e4b",
        "local_embedding_model": "embeddinggemma",
        "local_llm_timeout_seconds": "300",
    }
    for name, value in expected.items():
        field = Settings.model_fields[name]
        assert not field.is_required(), f"{name} should have a default"
        assert str(field.default).rstrip("/") == value, name


def test_environments_parse_from_the_compact_csv_form() -> None:
    settings = Settings(**{  # type: ignore[arg-type]
        **_VALID_KWARGS,
        "azdo_environments": (
            "PROD:refs/heads/main:release, STAGING:refs/heads/staging:release,"
            " DEV:refs/heads/develop"
        ),
    })
    assert [(e.name, e.ref, e.mode) for e in settings.environments] == [
        ("PROD", "refs/heads/main", "release"),
        ("STAGING", "refs/heads/staging", "release"),
        # Mode omitted: tracking the branch tip is the default, release
        # anchoring is the opt-in.
        ("DEV", "refs/heads/develop", "head"),
    ]
    assert settings.default_environment.name == "PROD"
    assert settings.tracked_refs == (
        "refs/heads/main", "refs/heads/staging", "refs/heads/develop"
    )


def test_a_single_production_environment_needs_no_configuration() -> None:
    settings = Settings(**_VALID_KWARGS)  # type: ignore[arg-type]
    assert [(e.name, e.ref, e.mode) for e in settings.environments] == [
        ("PROD", "refs/heads/main", "release")
    ]


@pytest.mark.parametrize(
    "spec",
    [
        "PROD",  # no ref
        "PROD:refs/heads/main:release:extra",  # too many fields
        "PROD:refs/heads/main:deployed",  # unknown mode
        "PROD:main:release",  # not a ref
        "PROD:refs/heads/main,PROD:refs/heads/other",  # duplicate name
        "",  # no environments at all
    ],
)
def test_malformed_environment_configuration_fails_at_startup(spec: str) -> None:
    """Parsed during validation rather than lazily, so a typo surfaces when the
    service starts instead of on the first query that happens to need it."""
    with pytest.raises(ValidationError):
        Settings(**{**_VALID_KWARGS, "azdo_environments": spec})  # type: ignore[arg-type]


def test_audit_rejects_sensitive_payload_fields() -> None:
    with pytest.raises(ValueError, match="sensitive audit fields"):
        audit("sync", content="private code")


def test_local_llm_timeout_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        Settings(**{**_VALID_KWARGS, "local_llm_timeout_seconds": 0})  # type: ignore[arg-type]


def test_default_release_pattern_matches_final_versions_only() -> None:
    """Bravo has 220 tags, and 164 are alpha/beta/rc/dev/migration builds;
    indexing each as a release costs a full extraction pass apiece."""
    settings = Settings(**_VALID_KWARGS)  # type: ignore[arg-type]
    pattern = settings.release_tag_pattern
    for tag in ("1.01", "3.244.0", "v2.1.0"):
        assert pattern.fullmatch(f"refs/tags/{tag}"), tag
    for tag in ("3.243.0-alpha.704", "3.242.0-beta.84", "3.243.0-rc", "Sprint169",
                "feat/sprint248/bronnoysund-autosync-job", "pickfrom-there"):
        assert not pattern.fullmatch(f"refs/tags/{tag}"), tag
    assert settings.azdo_release_limit == 5


def test_release_limit_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        Settings(**{**_VALID_KWARGS, "azdo_release_limit": 0})  # type: ignore[arg-type]


def test_invalid_release_pattern_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(**{**_VALID_KWARGS, "azdo_release_tag_pattern": "refs/tags/("})  # type: ignore[arg-type]


def test_document_settings_defaults() -> None:
    settings = Settings(**_VALID_KWARGS)  # type: ignore[arg-type]
    assert settings.document_conversion_enabled is True
    assert settings.document_convert_images is True
    assert settings.local_vision_model == "gemma4:e4b"
    assert settings.document_max_bytes == 20 * 1024 * 1024
    assert settings.spreadsheet_max_rows_per_sheet == 500


def test_privacy_settings_default_to_not_collecting() -> None:
    settings = Settings(**_VALID_KWARGS)  # type: ignore[arg-type]
    assert settings.collect_secrets is False
    assert settings.collect_user_info is False
    groups = {field.name: field.group for field in setting_fields()}
    assert groups["collect_secrets"] == "Privacy"
    assert groups["collect_user_info"] == "Privacy"


def test_document_settings_are_grouped_for_the_settings_ui() -> None:
    groups = {field.name: field.group for field in setting_fields()}
    assert groups["document_conversion_enabled"] == "Documents"
    assert groups["document_convert_images"] == "Documents"
    assert groups["document_max_bytes"] == "Documents"
    assert groups["spreadsheet_max_rows_per_sheet"] == "Documents"
    assert groups["local_vision_model"] == "Local models"


@pytest.mark.parametrize(
    ("name", "value"), [("document_max_bytes", 0), ("spreadsheet_max_rows_per_sheet", 0)]
)
def test_document_limits_must_be_positive(name: str, value: int) -> None:
    with pytest.raises(ValidationError):
        Settings(**{**_VALID_KWARGS, name: value})  # type: ignore[arg-type]
