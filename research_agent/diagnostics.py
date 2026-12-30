"""Redact environment credentials from diagnostic reports."""

import json
import re
from collections.abc import Mapping
from urllib.parse import quote

_CREDENTIAL_NAME = re.compile(
    r"(?:^|_)(?:KEY|SECRET|PASSWORD|TOKEN|CREDENTIALS?)(?:_|$)", re.IGNORECASE
)


def credential_pattern(*layers: Mapping[str, str]) -> re.Pattern | None:
    secrets = {
        variant
        for layer in layers
        for name, value in layer.items()
        if value
        and _CREDENTIAL_NAME.search(name)
        and name not in {"TOKEN_USAGE_LOG", "TOKEN_USAGE_REPORT_PATH"}
        for variant in (
            value,
            quote(value, safe=""),
            repr(value)[1:-1],
            json.dumps(value, ensure_ascii=False)[1:-1],
        )
    }
    if not secrets:
        return None
    return re.compile(
        "|".join(re.escape(value) for value in sorted(secrets, key=len, reverse=True))
    )


def redact(value, pattern: re.Pattern | None, *, keys: bool = False):
    if pattern is None:
        return value
    if isinstance(value, str):
        return pattern.sub("[redacted]", value)
    if isinstance(value, list):
        return [redact(item, pattern, keys=keys) for item in value]
    if isinstance(value, dict):
        return {
            (redact(key, pattern) if keys else key): redact(item, pattern, keys=keys)
            for key, item in value.items()
        }
    return value
