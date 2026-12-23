# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Credential discovery and final text redaction shared by runtime logs and CLI."""

import json
import os
import re
from collections.abc import Mapping

_CREDENTIAL = re.compile(r"(?:API_KEY|SECRET|PASSWORD|TOKEN|AUTHORIZATION|COOKIE|PRIVATE_KEY)$", re.I)
_ASSIGNMENT = re.compile(
    r"(?i)(\b(?:api[_-]?key|password|secret|access[_-]?token|auth[_-]?token|authorization)\s*[:=]\s*)"
    r"(?:Bearer\s+)?(?:\"[^\"]*\"|'[^']*'|[^\s,;}\"']+)"
)
_JSON_CREDENTIAL = re.compile(
    r'(?i)("(?:api[_-]?key|password|secret|(?:access_|auth_|refresh_)?token|authorization|cookie|private_key)"\s*:\s*)'
    r'"(?:\\.|[^"\\])*"'
)
_URL = re.compile(r"(https?://)[^\s/@]+(?::[^\s/@]*)?@", re.I)


def secrets_from(*values) -> tuple[str, ...]:
    found = set()

    def visit(value, credential=False):
        if isinstance(value, Mapping):
            for key, item in value.items():
                visit(item, credential or bool(_CREDENTIAL.search(str(key).replace("-", "_"))))
        elif isinstance(value, (list, tuple)):
            for item in value:
                visit(item, credential)
        elif credential and isinstance(value, str) and value:
            found.add(value)

    visit(os.environ)
    for value in values:
        visit(value)
    # SDK may serialize structured messages before passing them to handlers.
    for value in tuple(found):
        found.add(json.dumps(value, ensure_ascii=False)[1:-1])
        found.add(json.dumps(value, ensure_ascii=True)[1:-1])
    return tuple(sorted(found, key=len, reverse=True))


def redact_text(text: str, secrets: tuple[str, ...]) -> str:
    text = redact(text, secrets)
    text = _JSON_CREDENTIAL.sub(r'\1"[REDACTED]"', text)
    text = _URL.sub(r"\1[REDACTED]@", text)
    return _ASSIGNMENT.sub(r"\1[REDACTED]", text)


class SecretStream:
    """Hold a suffix so known secrets can span reads and line boundaries."""

    def __init__(self, secrets):
        self.secrets = tuple(secret for secret in secrets if secret)
        self.lookahead = max(map(len, self.secrets), default=1)
        self.pending = ""

    def feed(self, text, *, final=False):
        self.pending += text
        end = len(self.pending) if final else max(0, len(self.pending) - self.lookahead + 1)
        result = []
        position = 0
        while position < end:
            match = next(
                (secret for secret in self.secrets if self.pending.startswith(secret, position)),
                None,
            )
            if match is not None:
                result.append("[REDACTED]")
                position += len(match)
            else:
                result.append(self.pending[position])
                position += 1
        self.pending = self.pending[position:]
        return "".join(result)


def plain(value):
    if isinstance(value, Mapping):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [plain(v) for v in value]
    return value


def redact(value, secrets):
    """Redact discovered secrets in log values and keys without dropping colliding entries.

    The archive has separate field-based rules and retains the recorded keys.
    """
    value = plain(value)
    if isinstance(value, str):
        for secret in sorted(filter(None, secrets), key=len, reverse=True):
            value = value.replace(secret, "[REDACTED]")
        return value
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            safe_key = redact(key, secrets)
            unique_key = safe_key
            suffix = 2
            while unique_key in result:
                unique_key = f"{safe_key} [{suffix}]"
                suffix += 1
            result[unique_key] = redact(item, secrets)
        return result
    if isinstance(value, list):
        return [redact(v, secrets) for v in value]
    return value
