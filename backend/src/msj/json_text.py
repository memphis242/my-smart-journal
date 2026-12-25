"""JSON parsing that only yields text SQLite and UTF-8 responses can carry.

JSON escapes can encode lone surrogates (for example "\\ud800"). They decode into Python
strings that neither SQLite nor the UTF-8 response encoder accepts.
"""

import json
from typing import Any


def parse_json(data: bytes | str) -> Any:
    """Parse untrusted JSON, rejecting any string that is not valid Unicode text.

    Raises ValueError: UnicodeEncodeError for a lone surrogate, JSONDecodeError for bad syntax.
    """
    value = json.loads(data)
    pending = [value]
    while pending:
        match pending.pop():
            case str() as text:
                _require_text(text)
            case dict() as mapping:
                for key, child in mapping.items():
                    _require_text(key)
                    pending.append(child)
            case list() as items:
                pending.extend(items)
            case _:
                pass
    return value


def parse_stored_json(data: str) -> Any:
    """Parse JSON from the database, showing each lone surrogate as U+FFFD.

    Stored model output is append-only, so a bad escape is repaired on reading: one such
    value must not make the entry that holds it, or any list containing it, unreadable.
    """
    try:
        return parse_json(data)
    except UnicodeEncodeError:
        return _replace_surrogates(json.loads(data))


def _require_text(value: str) -> None:
    if not value.isascii():
        _ = value.encode("utf-8")


def _replace_surrogates(value: Any) -> Any:
    match value:
        case str():
            return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        case dict():
            return {
                _replace_surrogates(key): _replace_surrogates(child) for key, child in value.items()
            }
        case list():
            return [_replace_surrogates(item) for item in value]
        case _:
            return value
