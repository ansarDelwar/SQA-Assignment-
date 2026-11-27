from __future__ import annotations

import ipaddress
import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlparse, urlsplit, urlunsplit

SECRET_KEYS = re.compile(
    r"(?i)(authorization|api[-_]?key|token|secret|password|cookie|set-cookie|client_secret)"
)
BEARER = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]+")
BASIC = re.compile(r"(?i)\b(basic\s+)[A-Za-z0-9+/=]+")
OPENAI_KEY = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")
JWT = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
PREFIXED_CREDENTIAL = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{16}|sk_(?:live|test)_[A-Za-z0-9]{12,})\b"
)
SENSITIVE_ASSIGNMENT = re.compile(
    r"(?i)\b(authorization|api[-_]?key|access[-_]?token|refresh[-_]?token|password|client[-_]?secret)"
    r"(\s*[:=]\s*)([^\s,;&]+)"
)
URL_USERINFO = re.compile(r"(?i)\b(https?://)[^/@\s:]+:[^/@\s]+@")


def validate_base_url(value: str, allow_nonlocal: bool = False) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("base URL must be a nonempty URL without surrounding whitespace")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("base URL must be an absolute http(s) URL")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("base URL contains an invalid port") from exc
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("base URL cannot contain credentials")
    if parsed.params or parsed.query or parsed.fragment:
        raise ValueError("base URL cannot contain parameters, query, or fragment")
    if parsed.path not in {"", "/"}:
        raise ValueError("base URL must not contain a path")
    host = parsed.hostname.lower().rstrip(".")
    local = host == "localhost"
    try:
        local = local or ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    if not local and not allow_nonlocal:
        raise ValueError("non-loopback targets require --allow-nonlocal")
    return value.rstrip("/")


def sanitize(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(k): "[REDACTED]" if SECRET_KEYS.search(str(k)) else sanitize(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [sanitize(item) for item in value]
    if isinstance(value, tuple):
        return [sanitize(item) for item in value]
    if isinstance(value, str):
        redacted = URL_USERINFO.sub(r"\1[REDACTED]@", value)
        redacted = BEARER.sub(r"\1[REDACTED]", redacted)
        redacted = BASIC.sub(r"\1[REDACTED]", redacted)
        redacted = SENSITIVE_ASSIGNMENT.sub(r"\1\2[REDACTED]", redacted)
        redacted = OPENAI_KEY.sub("[REDACTED]", redacted)
        redacted = JWT.sub("[REDACTED]", redacted)
        return PREFIXED_CREDENTIAL.sub("[REDACTED]", redacted)
    return value


def sanitize_url(value: str) -> str:
    """Redact credentials in a URL without changing the URL used for transport."""

    parsed = urlsplit(value)
    query = []
    for key, item in parse_qsl(parsed.query, keep_blank_values=True):
        safe_value = "[REDACTED]" if SECRET_KEYS.search(key) else str(sanitize(item))
        query.append((key, safe_value))
    safe_query = urlencode(query, doseq=True)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, safe_query, ""))


def jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return value


def decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def walk(value: Any, path: tuple[str, ...] = ()) -> Iterable[tuple[tuple[str, ...], Any]]:
    yield path, value
    if isinstance(value, dict):
        for key, child in value.items():
            yield from walk(child, path + (str(key),))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from walk(child, path + (str(index),))


def find_first(value: Any, aliases: Iterable[str]) -> Any:
    wanted = {a.lower().replace("-", "_") for a in aliases}
    for path, child in walk(value):
        if path and path[-1].lower().replace("-", "_") in wanted and not isinstance(child, (dict, list)):
            return child
    return None


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON number {value}")


def response_json(response: Any) -> Any:
    try:
        return json.loads(
            response.text,
            parse_float=Decimal,
            parse_constant=_reject_json_constant,
        )
    except Exception:
        text = getattr(response, "text", "")
        return text[:10000]


def stable_json(value: Any) -> str:
    return json.dumps(jsonable(value), sort_keys=True, separators=(",", ":"), default=str)


def exact_json_bytes(value: Any) -> bytes:
    """Encode Decimal as JSON numbers without ever converting through binary float."""
    if value is None:
        return b"null"
    if value is True:
        return b"true"
    if value is False:
        return b"false"
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("non-finite Decimal values are forbidden in request bodies")
        return format(value, "f").encode("ascii")
    if isinstance(value, int):
        return str(value).encode("ascii")
    if isinstance(value, float):
        raise TypeError("binary floating-point values are forbidden in request bodies")
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).encode("utf-8")
    if isinstance(value, list):
        return b"[" + b",".join(exact_json_bytes(item) for item in value) + b"]"
    if isinstance(value, tuple):
        return exact_json_bytes(list(value))
    if isinstance(value, dict):
        pieces = []
        for key, item in value.items():
            pieces.append(exact_json_bytes(str(key)) + b":" + exact_json_bytes(item))
        return b"{" + b",".join(pieces) + b"}"
    raise TypeError(f"unsupported JSON value: {type(value).__name__}")
