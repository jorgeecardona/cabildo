"""Take keys and tokens out of the settings files an export holds.

A value is a key when the name of its setting says so (``token``, ``*_key``, ``password``) and it
is written out in the file. A reference to a key (``op://``, ``env:``, ``file:``, ``bedrock:``)
is not a key, so it stays.
"""

from __future__ import annotations

import json
import re
import tomllib
from typing import Any

_SECRET = re.compile(
    r"(^|[_-])(token|secret|password|passwd|passphrase|key|keys|apikey|otp|authorization|cookie)$",
    re.IGNORECASE,
)
_REFERENCES = ("op://", "env:", "file:", "bedrock:")
_ASSIGNMENT = re.compile(
    r"""(?P<head>(?:^|[{,])\s*["']?(?P<name>[\w-]+)["']?\s*=\s*)(?P<q>["'])(?P<value>(?:\\.|(?!(?P=q)).)*)(?P=q)""",
    re.MULTILINE,
)


def _is_key(value: str) -> bool:
    return bool(value) and not value.startswith(_REFERENCES)


def _has_key(node: Any, secret: bool = False) -> bool:
    if isinstance(node, dict):
        return any(_has_key(v, secret or bool(_SECRET.search(k))) for k, v in node.items())
    if isinstance(node, list):
        return any(_has_key(v, secret) for v in node)
    return secret and isinstance(node, str) and _is_key(node)


def toml_without_keys(text: str) -> str | None:
    """The TOML text with every written-out key emptied.

    None when the file cannot be read, or still holds a key afterwards (a multi-line string, a
    table of keys under other names): such a file is left out whole.
    """

    def empty(m: re.Match[str]) -> str:
        if _SECRET.search(m["name"]) and _is_key(m["value"]):
            return f"{m['head']}{m['q']}{m['q']}"
        return m[0]

    cleaned = _ASSIGNMENT.sub(empty, text)
    try:
        doc = tomllib.loads(cleaned)
    except tomllib.TOMLDecodeError:
        return None
    return None if _has_key(doc) else cleaned


def json_without_keys(text: str) -> str | None:
    """The JSON text without the settings that hold a key; None when the file is not JSON."""
    try:
        doc = json.loads(text)
    except ValueError:
        return None

    def clean(node: Any) -> Any:
        if isinstance(node, dict):
            return {
                k: clean(v)
                for k, v in node.items()
                if not (_SECRET.search(k) and _has_key(v, True))
            }
        if isinstance(node, list):
            return [clean(v) for v in node]
        return node

    return json.dumps(clean(doc), indent=2, ensure_ascii=False) + "\n"
