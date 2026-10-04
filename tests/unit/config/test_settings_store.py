import sqlite3

import pytest

from know_your_project.config import AdminCredentials, AdminNotConfiguredError, SettingsStore
from know_your_project.config.store import SettingsIncompleteError

_REQUIRED = {
    "azdo_organization": "https://dev.azure.com/acme",
    "azdo_project": "Project",
    "azdo_token": "a-real-looking-pat-token",
    "azdo_webhook_secret": "a-generated-webhook-secret-value",
    "neo4j_password": "a-strong-password",
    "mcp_jwt_jwks_uri": "https://login.example/jwks",
    "mcp_jwt_issuer": "https://login.example/",
    "mcp_jwt_audience": "know-your-project",
}


class ReversingCipher:
    """Stands in for the keyring-backed cipher: reversible, and visibly not
    the plaintext."""

    def __init__(self, key_id: str) -> None:
        self.key_id = key_id

    def encrypt(self, value: str) -> str:
        return "enc:" + value[::-1]

    def decrypt(self, token: str) -> str:
        return token.removeprefix("enc:")[::-1]


def _store(tmp_path) -> SettingsStore:
    return SettingsStore(tmp_path / "state.db", cipher_factory=ReversingCipher)


def test_secrets_are_encrypted_at_rest_and_masked_for_display(tmp_path) -> None:
    store = _store(tmp_path)
    store.set_many(_REQUIRED)

    with sqlite3.connect(tmp_path / "state.db") as connection:
        raw = dict(connection.execute("SELECT name, value FROM app_settings"))
    assert raw["azdo_token"] != _REQUIRED["azdo_token"]
    assert raw["azdo_project"] == "Project"
    assert store.display_values()["azdo_token"] == "********"
    assert store.load().azdo_token == _REQUIRED["azdo_token"]


def test_incomplete_settings_name_what_is_missing(tmp_path) -> None:
    store = _store(tmp_path)
    store.set("azdo_project", "Project")

    with pytest.raises(SettingsIncompleteError) as error:
        store.load()
    assert "azdo_token" in error.value.problems
    assert "azdo_project" not in error.value.problems


def test_invalid_value_is_refused_where_it_is_entered(tmp_path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ValueError, match="azdo_release_limit"):
        store.set("azdo_release_limit", "0")
    with pytest.raises(KeyError):
        store.set("not_a_setting", "x")
    assert store.values() == {}


def test_unset_restores_the_default(tmp_path) -> None:
    store = _store(tmp_path)
    store.set_many({**_REQUIRED, "azdo_release_limit": "3"})
    assert store.load().azdo_release_limit == 3
    store.unset("azdo_release_limit")
    assert store.load().azdo_release_limit == 5


def test_import_env_file_skips_retired_unknown_and_empty_keys(tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text(
        "# comment\n"
        + "".join(f"{key.upper()}={value}\n" for key, value in _REQUIRED.items())
        + 'AZDO_REPOSITORIES="Bravo"\n'
        "AZDO_RELEASE_TAG_PREFIX=refs/tags/\n"
        "CHECKPOINT_DB=./data/state.db\n"
        "SOMETHING_ELSE=1\n"
        "MCP_REQUIRED_SCOPES=\n",
        encoding="utf-8",
    )
    store = _store(tmp_path)

    imported = store.import_env_file(env)

    assert "azdo_repositories" in imported
    assert "azdo_release_tag_prefix" not in imported and "checkpoint_db" not in imported
    assert "mcp_required_scopes" not in imported
    assert store.load().repositories == ("Bravo",)


def test_admin_credentials_come_from_the_environment(monkeypatch) -> None:
    monkeypatch.delenv("KYP_ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("KYP_ADMIN_PASSWORD", raising=False)
    with pytest.raises(AdminNotConfiguredError):
        AdminCredentials.from_env()

    monkeypatch.setenv("KYP_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("KYP_ADMIN_PASSWORD", "short")
    with pytest.raises(AdminNotConfiguredError):
        AdminCredentials.from_env()

    monkeypatch.setenv("KYP_ADMIN_PASSWORD", "a-long-enough-password")
    admin = AdminCredentials.from_env()
    assert admin.verify("admin", "a-long-enough-password")
    assert not admin.verify("admin", "wrong-password-value")
    assert "a-long-enough-password" not in repr(admin)
