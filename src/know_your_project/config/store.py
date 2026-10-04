import sqlite3
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any

from pydantic import TypeAdapter, ValidationError

from know_your_project.settings import SettingField, Settings, setting_field, setting_fields

from .secrets import KeyringCipher, SecretCipher

# Settings that used to live in .env and have no equivalent any more; an
# import skips them instead of failing on them.
_RETIRED = {"checkpoint_db", "azdo_release_tag_prefix"}


class SettingsIncompleteError(ValueError):
    """The stored settings don't make a runnable configuration yet."""

    def __init__(self, problems: Mapping[str, str]) -> None:
        self.problems = dict(problems)
        lines = "; ".join(f"{name}: {problem}" for name, problem in self.problems.items())
        super().__init__(f"settings are incomplete or invalid: {lines}")


def _problems(error: ValidationError) -> dict[str, str]:
    problems: dict[str, str] = {}
    for item in error.errors():
        name = ".".join(str(part) for part in item["loc"]) or "settings"
        problems.setdefault(name, item["msg"])
    return problems


class SettingsStore:
    """Settings in the app's SQLite state database, secrets encrypted.

    Values are stored as the text an operator typed, validated one field at a
    time on write so a bad value is refused where it's entered, and as a
    whole on load, where cross-field rules (environments) apply."""

    def __init__(
        self,
        path: str | Path,
        cipher_factory: Callable[[str], SecretCipher] | None = None,
    ) -> None:
        self._path = Path(path)
        self._cipher_factory = cipher_factory or (
            lambda key_id: KeyringCipher(key_id, fallback_dir=self._path.parent)
        )
        self._cipher: SecretCipher | None = None

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # Closed on exit, not just committed: a lingering handle keeps the
        # file locked on Windows, and `kyp reset` deletes it.
        connection = self._open()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _open(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self._path)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS app_settings ("
            "name TEXT PRIMARY KEY, value TEXT NOT NULL, encrypted INTEGER NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS app_meta (name TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        return connection

    def _secrets(self, connection: sqlite3.Connection) -> SecretCipher:
        if self._cipher is None:
            row = connection.execute(
                "SELECT value FROM app_meta WHERE name = 'secret_key_id'"
            ).fetchone()
            if row is None:
                key_id = f"settings-key-{uuid.uuid4()}"
                connection.execute(
                    "INSERT INTO app_meta (name, value) VALUES ('secret_key_id', ?)", (key_id,)
                )
                connection.commit()
            else:
                key_id = row[0]
            self._cipher = self._cipher_factory(key_id)
        return self._cipher

    def values(self) -> dict[str, str]:
        """Every stored value, secrets decrypted. Never render this directly;
        use `display_values` for anything a person sees."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT name, value, encrypted FROM app_settings"
            ).fetchall()
            return {
                name: self._secrets(connection).decrypt(value) if encrypted else value
                for name, value, encrypted in rows
            }

    def display_values(self) -> dict[str, str | None]:
        """Every known setting as it's safe to show: secrets masked, unset
        values None."""
        with self._connect() as connection:
            rows = connection.execute("SELECT name, value, encrypted FROM app_settings")
            stored = {name: (value, bool(encrypted)) for name, value, encrypted in rows}
        shown: dict[str, str | None] = {}
        for field in setting_fields():
            if field.name not in stored:
                shown[field.name] = None
            elif field.secret:
                shown[field.name] = "********"
            else:
                shown[field.name] = stored[field.name][0]
        return shown

    @staticmethod
    def validate_value(field: SettingField, value: str) -> None:
        info = Settings.model_fields[field.name]
        adapter: TypeAdapter[Any] = TypeAdapter(Annotated[info.annotation, info])
        try:
            adapter.validate_python(value)
        except ValidationError as exc:
            message = exc.errors()[0]["msg"]
            raise ValueError(f"{field.name}: {message}") from exc

    def set(self, name: str, value: str) -> None:
        self.set_many({name: value})

    def set_many(self, values: Mapping[str, str]) -> None:
        fields = [(setting_field(name), value) for name, value in values.items()]
        for field, value in fields:
            self.validate_value(field, value)
        with self._connect() as connection:
            for field, value in fields:
                stored = self._secrets(connection).encrypt(value) if field.secret else value
                connection.execute(
                    "INSERT INTO app_settings (name, value, encrypted) VALUES (?, ?, ?) "
                    "ON CONFLICT(name) DO UPDATE SET value = excluded.value, "
                    "encrypted = excluded.encrypted",
                    (field.name, stored, int(field.secret)),
                )

    def unset(self, name: str) -> None:
        setting_field(name)
        with self._connect() as connection:
            connection.execute("DELETE FROM app_settings WHERE name = ?", (name,))

    def problems(self) -> dict[str, str]:
        """What stops the stored settings from loading; empty when they do."""
        try:
            self.load()
        except SettingsIncompleteError as exc:
            return exc.problems
        return {}

    def load(self) -> Settings:
        try:
            return Settings.model_validate(self.values())
        except ValidationError as exc:
            raise SettingsIncompleteError(_problems(exc)) from exc

    def import_env_file(self, path: str | Path) -> list[str]:
        """Copy the settings in a legacy .env file into the store. Returns the
        names imported; empty values and unknown or retired keys are skipped."""
        return self.import_pairs(_read_env_file(Path(path)))

    def import_pairs(self, pairs: Iterable[tuple[str, str]]) -> list[str]:
        known = {field.name for field in setting_fields()}
        chosen = {
            key.lower(): value
            for key, value in pairs
            if value and key.lower() in known and key.lower() not in _RETIRED
        }
        self.set_many(chosen)
        return sorted(chosen)


def _read_env_file(path: Path) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        pairs.append((key.strip(), value))
    return pairs
