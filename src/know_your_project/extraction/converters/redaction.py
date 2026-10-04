import re

# Baseline patterns, to be confirmed with the AI team. Order matters: emails and
# phone numbers are masked first so their digits can't be mistaken for national ids.
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[email]"),
    # Only literal spaces between digits: a phone number never spans a line break.
    (re.compile(r"\+\d(?: ?\d){6,14}"), "[phone]"),
    # Norwegian fødselsnummer: 11 digits.
    (re.compile(r"\b\d{11}\b"), "[national-id]"),
    # Swedish personnummer: YYMMDD-NNNN and YYYYMMDD[-]NNNN.
    (re.compile(r"\b\d{6}[-+]\d{4}\b"), "[national-id]"),
    (re.compile(r"\b\d{8}-?\d{4}\b"), "[national-id]"),
)


def redact(text: str) -> str:
    """Mask contact details and national ids before text is stored or sent to an LLM."""
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text
