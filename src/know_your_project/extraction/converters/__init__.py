from collections.abc import Sequence
from typing import Protocol

from know_your_project.extraction.converters.redaction import redact


class DocumentConversionError(Exception):
    """The input is corrupt or unreadable, as opposed to merely unsupported."""


class DocumentConverter(Protocol):
    suffixes: tuple[str, ...]  # lowercase, with the leading dot

    async def convert(self, data: bytes, name: str) -> str: ...


class DocumentConverters:
    """Routes a file to the converter that owns its suffix and redacts what comes back."""

    def __init__(self, converters: Sequence[DocumentConverter]) -> None:
        self._converters = tuple(converters)

    @property
    def suffixes(self) -> tuple[str, ...]:
        return tuple(suffix for converter in self._converters for suffix in converter.suffixes)

    def supports(self, name: str) -> bool:
        return self._find(name) is not None

    async def convert(self, data: bytes, name: str) -> str:
        converter = self._find(name)
        if converter is None:
            raise ValueError(f"No document converter for {name!r}")
        # Redact here, not per converter, so no converter can forget it.
        return redact(await converter.convert(data, name))

    async def aclose(self) -> None:
        for converter in self._converters:
            aclose = getattr(converter, "aclose", None)
            if aclose is not None:
                await aclose()

    def _find(self, name: str) -> DocumentConverter | None:
        lowered = name.lower()
        for converter in self._converters:
            if lowered.endswith(converter.suffixes):
                return converter
        return None


__all__ = ["DocumentConversionError", "DocumentConverter", "DocumentConverters", "redact"]
