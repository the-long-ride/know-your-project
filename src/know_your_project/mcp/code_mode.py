"""Interpret a small data-only subset of JavaScript; never run JavaScript on the host."""

import asyncio
import json
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from mcp.server.mcpserver.exceptions import ToolError

ALLOWED_QUERIES = frozenset(
    {
        "search_project_knowledge",
        "get_feature",
        "get_component",
        "get_screen_spec",
        "get_release_changes",
        "compare_releases",
        "trace_work_item",
    }
)
MAX_SCRIPT_BYTES = 4096
MAX_CALLS = 8
MAX_RESULT_BYTES = 65_536
PLAN_TIMEOUT_SECONDS = 15
Query = Callable[[str, dict[str, object]], Awaitable[object]]

_NAME = r"[a-zA-Z][a-zA-Z0-9_]{0,31}"
_CALL = re.compile(rf"const ({_NAME}) = await tools\.({_NAME})\((.*)\);")
_RETURN = re.compile(r"return (.+);")
_REFERENCE = re.compile(rf"({_NAME})((?:\.{_NAME}|\[[0-9]{{1,4}}\]){{0,6}})")
_PATH_SEGMENT = re.compile(rf"\.({_NAME})|\[([0-9]{{1,4}})\]")
_OBJECT_KEY = re.compile(rf'"({_NAME})"\s*:\s*')


@dataclass(frozen=True)
class _Reference:
    name: str
    path: tuple[str | int, ...]


def _reference(text: str, names: set[str]) -> _Reference:
    match = _REFERENCE.fullmatch(text)
    if match is None or match[1] not in names:
        raise ValueError
    path = tuple(key if key else int(index) for key, index in _PATH_SEGMENT.findall(match[2]))
    return _Reference(match[1], path)


def _reject_constant(_: str) -> object:
    raise ValueError


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError
    return value


_DECODER = json.JSONDecoder(parse_constant=_reject_constant, parse_float=_finite_float)


def _arguments(text: str, names: set[str]) -> dict[str, object]:
    """An object of quoted keys and either JSON values or prior-result references."""
    text = text.strip()
    if not (text.startswith("{") and text.endswith("}")):
        raise ValueError
    rest = text[1:-1].strip()
    args: dict[str, object] = {}
    while rest:
        key = _OBJECT_KEY.match(rest)
        if key is None or key[1] in args:
            raise ValueError
        value = rest[key.end() :].strip()
        if (
            value.startswith(('"', "{", "[", "-"))
            or value[:1].isdigit()
            or re.match(r"(true|false|null)(?=\s*(?:,|$))", value)
        ):
            item, end = _DECODER.raw_decode(value)
        else:
            end = value.find(",")
            if end == -1:
                end = len(value)
            item = _reference(value[:end].strip(), names)
        args[key[1]] = item
        rest = value[end:].strip()
        if rest:
            if not rest.startswith(",") or not rest[1:].strip():
                raise ValueError
            rest = rest[1:].strip()
    return args


def _resolve(value: object, results: dict[str, object]) -> object:
    if not isinstance(value, _Reference):
        return value
    current = results[value.name]
    for key in value.path:
        if isinstance(current, dict) and isinstance(key, str):
            if key not in current:
                raise ToolError("Code Mode result field was not found.")
            current = current[key]
        elif isinstance(current, list) and isinstance(key, int) and key < len(current):
            current = current[key]
        else:
            raise ToolError("Code Mode result field was not found.")
    return current


def _parse(script: str) -> tuple[list[tuple[str, str, dict[str, object]]], _Reference]:
    if len(script.encode()) > MAX_SCRIPT_BYTES:
        raise ValueError
    lines = [line.strip() for line in script.splitlines() if line.strip()]
    if not 2 <= len(lines) <= MAX_CALLS + 1:
        raise ValueError
    names: set[str] = set()
    steps: list[tuple[str, str, dict[str, object]]] = []
    for line in lines[:-1]:
        call = _CALL.fullmatch(line)
        if call is None or call[1] in names or call[2] not in ALLOWED_QUERIES:
            raise ValueError
        steps.append((call[1], call[2], _arguments(call[3], names)))
        names.add(call[1])
    result = _RETURN.fullmatch(lines[-1])
    if result is None:
        raise ValueError
    return steps, _reference(result[1], names)


async def run_plan(script: str, query: Query) -> object:
    try:
        steps, output = _parse(script)
    except (ValueError, RecursionError) as exc:
        raise ToolError("Invalid Code Mode script.") from exc

    results: dict[str, object] = {}
    size = 0
    try:
        async with asyncio.timeout(PLAN_TIMEOUT_SECONDS):
            for name, operation, arguments in steps:
                result = await query(
                    operation, {key: _resolve(value, results) for key, value in arguments.items()}
                )
                size += len(json.dumps(result, allow_nan=False).encode())
                if size > MAX_RESULT_BYTES:
                    raise ToolError("Code Mode results exceeded the size limit.")
                results[name] = result
    except TimeoutError as exc:
        raise ToolError("Code Mode plan timed out.") from exc
    return _resolve(output, results)
