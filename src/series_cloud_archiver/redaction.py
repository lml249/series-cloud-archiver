from __future__ import annotations

import re
from typing import Dict, List


SENSITIVE_QUERY_RE = re.compile(
    r"(?i)([?&](?:token|api[_-]?key|apikey|password|passwd|pwd|secret|cookie|authorization|auth|sign|access[_-]?key|refresh[_-]?token|pick[_-]?code|pickcode|receive[_-]?code|share[_-]?code|share[_-]?id)=)[^&#\s\"'<>]+"
)
AUTH_HEADER_RE = re.compile(r"(?im)^(\s*(?:authorization|cookie|x-emby-token|x-mediabrowser-token)\s*[:=]\s*)[^\r\n]+")
TOKEN_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(token|api[_-]?key|apikey|password|passwd|pwd|secret|authorization|auth|sign|cookie|access[_-]?key|access[_-]?token|refresh[_-]?token|pick[_-]?code|pickcode|receive[_-]?code|share[_-]?code|share[_-]?id)\s*[:=]\s*[^,\s\"'<>]+"
)
QUOTED_SENSITIVE_ASSIGNMENT_RE = re.compile(
    r"""(?i)((["'])(?:token|api[_-]?key|apikey|password|passwd|pwd|secret|authorization|auth|sign|cookie|access[_-]?key|access[_-]?token|refresh[_-]?token|pick[_-]?code|pickcode|receive[_-]?code|share[_-]?code|share[_-]?id)\2\s*:\s*)(["'])(?:\\.|(?!\3).)*\3"""
)
SENSITIVE_FIELD_NAMES = {
    "token",
    "apikey",
    "password",
    "passwd",
    "pwd",
    "secret",
    "authorization",
    "auth",
    "sign",
    "cookie",
    "accesskey",
    "accesstoken",
    "refreshtoken",
    "pickcode",
    "receivecode",
    "sharecode",
    "shareid",
    "xembytoken",
    "xmediabrowsertoken",
}


def redact_sensitive_text(value: str, max_length: int = 1000) -> str:
    redacted = SENSITIVE_QUERY_RE.sub(r"\1[REDACTED]", value)
    redacted = AUTH_HEADER_RE.sub(r"\1[REDACTED]", redacted)
    redacted = TOKEN_ASSIGNMENT_RE.sub(lambda match: f"{match.group(1)}=[REDACTED]", redacted)
    redacted = QUOTED_SENSITIVE_ASSIGNMENT_RE.sub(
        lambda match: f'{match.group(1)}{match.group(3)}[REDACTED]{match.group(3)}',
        redacted,
    )
    if len(redacted) > max_length:
        return redacted[:max_length] + "...[TRUNCATED]"
    return redacted


def redact_sensitive_data(value: object) -> object:
    if isinstance(value, dict):
        redacted: Dict[object, object] = {}
        for key, item in value.items():
            redacted[key] = "[REDACTED]" if _is_sensitive_field(key) else redact_sensitive_data(item)
        return redacted
    if isinstance(value, list):
        redacted_items: List[object] = []
        for item in value:
            redacted_items.append(redact_sensitive_data(item))
        return redacted_items
    if isinstance(value, str):
        return redact_sensitive_text(value)
    return value


def _is_sensitive_field(value: object) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", str(value).casefold())
    return normalized in SENSITIVE_FIELD_NAMES
