"""Last-line secret redaction before storing or rendering diagnostic data."""
from __future__ import annotations
import re
import threading
from collections import deque
from typing import Any

SENSITIVE_KEY = re.compile(r'(password|passwd|secret|token|credential|api[_-]?key|authorization|cookie)', re.I)
TOKEN = re.compile(r'(?i)(?:bearer\s+\S+|(?:password|token|api[_-]?key|secret)\s*[:=]\s*[^\s,;]+)')
URL_AUTH = re.compile(r'(https?://)[^\s/@]+:[^\s/@]+@', re.I)
_runtime_secrets = deque(maxlen=32)
_secret_lock = threading.RLock()


def register_secrets(values):
    """Retain a bounded denylist of active/replaced in-app credentials in memory."""
    with _secret_lock:
        for value in values:
            if isinstance(value, str) and len(value) >= 6 and value not in _runtime_secrets:
                _runtime_secrets.append(value)


def registered_secrets() -> tuple[str, ...]:
    with _secret_lock:
        return tuple(_runtime_secrets)


def redact_exact(value: Any, secrets: list[str] | None = None) -> Any:
    """Replace only known secret values, leaving ordinary text (e.g. changelogs) untouched."""
    if isinstance(value, dict):
        return {str(k): redact_exact(v, secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_exact(v, secrets) for v in value]
    if isinstance(value, str):
        for secret in (*registered_secrets(), *(secrets or [])):
            value = value.replace(secret, '[redacted]')
    return value


def redact(value: Any, secrets: list[str] | None = None) -> Any:
    # The denylist is read once per call rather than once per string: a release holds thousands of strings.
    known = tuple(s for s in (*registered_secrets(), *(secrets or [])) if s)

    def walk(item: Any) -> Any:
        if isinstance(item, dict):
            return {str(k): '[redacted]' if SENSITIVE_KEY.search(str(k)) else walk(v) for k, v in item.items()}
        if isinstance(item, (list, tuple)):
            return [walk(v) for v in item]
        if isinstance(item, str):
            for secret in known:
                if secret in item:
                    item = item.replace(secret, '[redacted]')
            return URL_AUTH.sub(r'\1[redacted]@', TOKEN.sub('[redacted]', item))
        return item

    return walk(value)
