import sqlite3

from typer.testing import CliRunner

from know_your_project import cli
from know_your_project.config import SettingsStore

runner = CliRunner()


class ReversingCipher:
    def __init__(self, key_id: str) -> None:
        pass

    def encrypt(self, value: str) -> str:
        return "enc:" + value[::-1]

    def decrypt(self, token: str) -> str:
        return token.removeprefix("enc:")[::-1]


def _use_fake_cipher(monkeypatch) -> None:
    original = SettingsStore.__init__

    def init(self, path, cipher_factory=None):  # type: ignore[no-untyped-def]
        original(self, path, cipher_factory=ReversingCipher)

    monkeypatch.setattr(SettingsStore, "__init__", init)


def test_set_and_show_settings_never_prints_a_secret(tmp_path, monkeypatch) -> None:
    _use_fake_cipher(monkeypatch)
    data = ["--data-dir", str(tmp_path)]

    result = runner.invoke(cli.app, [*data, "settings", "set", "AZDO-PROJECT", "Project"])
    assert result.exit_code == 0, result.output
    # A secret given without a value is prompted for, keeping it out of
    # shell history.
    result = runner.invoke(
        cli.app, [*data, "settings", "set", "azdo_token"], input="a-real-looking-pat-token\n"
    )
    assert result.exit_code == 0, result.output

    shown = runner.invoke(cli.app, [*data, "settings", "show"])
    assert shown.exit_code == 0, shown.output
    assert "Project" in shown.output
    assert "a-real-looking-pat-token" not in shown.output
    with sqlite3.connect(tmp_path / "state.db") as connection:
        stored = dict(connection.execute("SELECT name, value FROM app_settings"))
    assert stored["azdo_token"] != "a-real-looking-pat-token"


def test_invalid_setting_is_rejected(tmp_path, monkeypatch) -> None:
    _use_fake_cipher(monkeypatch)
    result = runner.invoke(
        cli.app, ["--data-dir", str(tmp_path), "settings", "set", "azdo_release_limit", "0"]
    )
    assert result.exit_code == 1
    result = runner.invoke(cli.app, ["--data-dir", str(tmp_path), "settings", "set", "nope", "1"])
    assert result.exit_code == 1


def test_sync_with_incomplete_settings_explains_how_to_fix(tmp_path, monkeypatch) -> None:
    _use_fake_cipher(monkeypatch)
    result = runner.invoke(cli.app, ["--data-dir", str(tmp_path), "sync"])
    assert result.exit_code == 1
    assert "kyp settings set" in result.output


def test_reset_keeps_settings(tmp_path, monkeypatch) -> None:
    _use_fake_cipher(monkeypatch)
    data = ["--data-dir", str(tmp_path)]
    runner.invoke(cli.app, [*data, "settings", "set", "azdo_project", "Project"])
    with sqlite3.connect(tmp_path / "state.db") as connection:
        connection.execute("CREATE TABLE checkpoints (x TEXT)")

    result = runner.invoke(cli.app, [*data, "reset", "--no-graph", "--yes"])

    assert result.exit_code == 0, result.output
    with sqlite3.connect(tmp_path / "state.db") as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    assert "checkpoints" not in tables
    assert "app_settings" in tables
