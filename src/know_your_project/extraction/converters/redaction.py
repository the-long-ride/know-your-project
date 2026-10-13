import re
from dataclasses import dataclass

# Baseline patterns, to be confirmed with the AI team. Order matters within each group:
# emails and phone numbers are masked first so their digits can't be mistaken for
# national ids.
_USER_INFO: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[email]"),
    # Only literal spaces between digits: a phone number never spans a line break.
    (re.compile(r"\+\d(?: ?\d){6,14}"), "[phone]"),
    # Norwegian fødselsnummer: 11 digits.
    (re.compile(r"\b\d{11}\b"), "[national-id]"),
    # Swedish personnummer: YYMMDD-NNNN and YYYYMMDD[-]NNNN.
    (re.compile(r"\b\d{6}[-+]\d{4}\b"), "[national-id]"),
    (re.compile(r"\b\d{8}-?\d{4}\b"), "[national-id]"),
)

# Credentials by their shape. Kept to formats that are unmistakable, so ordinary text
# and identifiers are not mangled.
_SECRETS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL
        ),
        "[secret]",
    ),
    (re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}"), "[secret]"),  # JWT
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[secret]"),  # AWS access key id
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"), "[secret]"),  # GitHub token
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"), "[secret]"),  # Slack token
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"), "[secret]"),  # API secret key
    (re.compile(r"\b[a-z2-7]{52}\b"), "[secret]"),  # Azure DevOps personal access token
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{16,}"), r"\1[secret]"),
    # name = value, name: value, "name": "value" and ";Password=value;" in connection
    # strings, for names that say what they hold. The name and separator stay.
    (
        re.compile(
            r"""(?ix)
            (\b[\w.-]*(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?key|account[_-]?key
            |token)[\w.-]*["']?\s*[:=]\s*["']?)
            ([^\s"';,]{6,})
            """
        ),
        r"\1[secret]",
    ),
)


@dataclass(frozen=True)
class Redactor:
    """Masks what must not reach storage, a model or the knowledge base.

    Both kinds are masked by default; each flag is switched off only by an explicit
    setting (`collect_secrets`, `collect_user_info`).
    """

    mask_secrets: bool = True
    mask_user_info: bool = True

    def __call__(self, text: str) -> str:
        # Secrets first: a credential can contain an "@" or digits that user-info
        # patterns would otherwise cut up.
        patterns = (
            *(_SECRETS if self.mask_secrets else ()),
            *(_USER_INFO if self.mask_user_info else ()),
        )
        for pattern, replacement in patterns:
            text = pattern.sub(replacement, text)
        return text


def redact(text: str) -> str:
    """Mask contact details, national ids and secrets: the strictest default."""
    return Redactor()(text)
