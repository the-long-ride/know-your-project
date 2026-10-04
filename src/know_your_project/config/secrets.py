import os
from pathlib import Path
from typing import Protocol

import keyring
from cryptography.fernet import Fernet, InvalidToken
from keyring.backends.fail import Keyring as NoKeyring
from keyring.errors import KeyringError

from know_your_project.infrastructure.logging import audit

_SERVICE = "know-your-project"


class SecretCipher(Protocol):
    def encrypt(self, value: str) -> str: ...

    def decrypt(self, token: str) -> str: ...


class SecretUnreadableError(RuntimeError):
    pass


class KeyringCipher:
    """Fernet encryption with the key held in the OS keyring (Windows
    Credential Manager, macOS Keychain, Secret Service). The settings database
    then holds only ciphertext, and a copy of it is unreadable on another
    machine or user account."""

    def __init__(self, key_id: str, fallback_dir: Path | None = None) -> None:
        self._key_id = key_id
        self._fallback_dir = fallback_dir
        self._fernet: Fernet | None = None

    def _cipher(self) -> Fernet:
        if self._fernet is None:
            self._fernet = Fernet(self._key().encode())
        return self._fernet

    def _key(self) -> str:
        if not isinstance(keyring.get_keyring(), NoKeyring):
            try:
                key = keyring.get_password(_SERVICE, self._key_id)
                if key is None:
                    key = Fernet.generate_key().decode()
                    keyring.set_password(_SERVICE, self._key_id, key)
                return key
            except KeyringError:
                if self._fallback_dir is None:
                    raise
        if self._fallback_dir is None:
            raise SecretUnreadableError("no OS keyring is available to hold the settings key")
        return self._file_key(self._fallback_dir)

    def _file_key(self, directory: Path) -> str:
        # Only where no OS keyring exists at all, i.e. a headless Linux
        # container: the key sits in the data directory, readable by this
        # user only, so protect that volume like the secrets themselves.
        path = directory / f"{self._key_id}.key"
        if not path.exists():
            directory.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(Fernet.generate_key().decode())
            audit("settings_key_in_file", reason="no OS keyring available")
        return path.read_text(encoding="utf-8").strip()

    def encrypt(self, value: str) -> str:
        return self._cipher().encrypt(value.encode()).decode()

    def decrypt(self, token: str) -> str:
        try:
            return self._cipher().decrypt(token.encode()).decode()
        except InvalidToken as exc:
            raise SecretUnreadableError(
                "a stored secret can't be decrypted with this machine's key; "
                "set it again with `kyp settings set`"
            ) from exc
