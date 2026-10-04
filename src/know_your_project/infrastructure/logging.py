import json
import logging
from collections.abc import Callable

logger = logging.getLogger("know_your_project")
_FORBIDDEN = {
    "content",
    "source_content",
    "episode_body",
    "token",
    "password",
    "azdo_token",
}

AuditListener = Callable[[str, dict[str, object]], None]
_listeners: list[AuditListener] = []


def add_audit_listener(listener: AuditListener) -> None:
    """Receive every audit event in-process, e.g. to show sync progress. A
    listener must be quick and must not raise; it runs on the caller's thread."""
    _listeners.append(listener)


def remove_audit_listener(listener: AuditListener) -> None:
    if listener in _listeners:
        _listeners.remove(listener)


def audit(event: str, **fields: object) -> None:
    bad = _FORBIDDEN.intersection(fields)
    if bad:
        raise ValueError(f"sensitive audit fields: {sorted(bad)}")
    logger.info(json.dumps({"event": event, **fields}, default=str, sort_keys=True))
    for listener in tuple(_listeners):
        listener(event, fields)
