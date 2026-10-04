import hmac
import os
from dataclasses import dataclass

USERNAME_VARIABLE = "KYP_ADMIN_USERNAME"
PASSWORD_VARIABLE = "KYP_ADMIN_PASSWORD"
_MIN_PASSWORD_LENGTH = 12


class AdminNotConfiguredError(RuntimeError):
    pass


@dataclass(frozen=True)
class AdminCredentials:
    """The web UI's single admin login. Deliberately environment-only, unlike
    every other setting: the settings database is what the admin edits, so it
    can't also be what decides who the admin is."""

    username: str
    password: str

    def __repr__(self) -> str:
        return f"AdminCredentials(username={self.username!r}, password=***)"

    @classmethod
    def from_env(cls) -> "AdminCredentials":
        username = os.environ.get(USERNAME_VARIABLE, "").strip()
        password = os.environ.get(PASSWORD_VARIABLE, "")
        if not username or not password:
            raise AdminNotConfiguredError(
                f"set {USERNAME_VARIABLE} and {PASSWORD_VARIABLE} to use the web UI"
            )
        if len(password) < _MIN_PASSWORD_LENGTH:
            raise AdminNotConfiguredError(
                f"{PASSWORD_VARIABLE} must be at least {_MIN_PASSWORD_LENGTH} characters"
            )
        return cls(username=username, password=password)

    def verify(self, username: str, password: str) -> bool:
        # Compare both, always, so timing doesn't reveal which one was wrong.
        user_ok = hmac.compare_digest(username.encode(), self.username.encode())
        password_ok = hmac.compare_digest(password.encode(), self.password.encode())
        return user_ok and password_ok
