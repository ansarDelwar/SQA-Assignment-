from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from threading import Lock
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

import httpx

from .utils import exact_json_bytes, response_json, sanitize, sanitize_url, validate_base_url


@dataclass
class ApiResult:
    timestamp: datetime
    method: str
    url: str
    request_body: Any
    status_code: int | None
    response_body: Any
    duration_ms: float
    error: str | None = None
    error_kind: Literal["transport"] | None = None

    @property
    def ok(self) -> bool:
        return self.status_code is not None and 200 <= self.status_code < 300


class ActionLimitExceeded(RuntimeError):
    pass


class ApiClient:
    """Bounded client that accepts only relative paths under one validated origin."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 10.0,
        max_actions: int = 100,
        allow_nonlocal: bool = False,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = validate_base_url(base_url, allow_nonlocal)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a positive finite number")
        if isinstance(max_actions, bool) or not isinstance(max_actions, int) or max_actions < 1:
            raise ValueError("max_actions must be a positive integer")
        self.max_actions = max_actions
        self._action_count = 0
        self._state_lock = Lock()
        self.history: list[ApiResult] = []
        self._http = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
            headers={"User-Agent": "p2p-qa/0.1"},
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "ApiClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def action_count(self) -> int:
        with self._state_lock:
            return self._action_count

    @property
    def remaining_actions(self) -> int:
        with self._state_lock:
            return self.max_actions - self._action_count

    def _reserve_action(self) -> None:
        """Atomically reserve one outbound action before any transport call."""

        with self._state_lock:
            if self._action_count >= self.max_actions:
                raise ActionLimitExceeded(f"maximum action count {self.max_actions} reached")
            self._action_count += 1

    def _record(self, result: ApiResult) -> None:
        with self._state_lock:
            self.history.append(result)

    @staticmethod
    def _origin(url: str) -> tuple[str, str, int]:
        parsed = urlsplit(url)
        if not parsed.hostname:
            raise ValueError("URL has no hostname")
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        return parsed.scheme.lower(), parsed.hostname.lower().rstrip("."), port

    def _safe_url(self, path: str) -> str:
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
            raise ValueError("API request path must be root-relative")
        if "\\" in path or any(ord(character) < 32 or ord(character) == 127 for character in path):
            raise ValueError("API request path contains forbidden characters")
        parsed_path = urlsplit(path)
        if parsed_path.scheme or parsed_path.netloc or parsed_path.fragment:
            raise ValueError("API request path cannot contain an origin or fragment")
        target = urljoin(self.base_url + "/", path.lstrip("/"))
        if self._origin(target) != self._origin(self.base_url):
            raise ValueError("request escaped configured base URL")
        return target

    def request(self, method: str, path: str, *, json: Any = None) -> ApiResult:
        target = self._safe_url(path)
        request_content = exact_json_bytes(json) if json is not None else None
        self._reserve_action()
        started_at = datetime.now(timezone.utc)
        before = time.perf_counter()
        try:
            kwargs = {}
            if request_content is not None:
                kwargs = {
                    "content": request_content,
                    "headers": {"Content-Type": "application/json"},
                }
            response = self._http.request(method.upper(), target, **kwargs)
            result = ApiResult(
                timestamp=started_at,
                method=method.upper(),
                url=sanitize_url(target),
                request_body=sanitize(json),
                status_code=response.status_code,
                response_body=sanitize(response_json(response)),
                duration_ms=round((time.perf_counter() - before) * 1000, 3),
            )
        except httpx.TransportError as exc:
            result = ApiResult(
                timestamp=started_at,
                method=method.upper(),
                url=sanitize_url(target),
                request_body=sanitize(json),
                status_code=None,
                response_body=None,
                duration_ms=round((time.perf_counter() - before) * 1000, 3),
                error=str(sanitize(f"{type(exc).__name__}: {exc}")),
                error_kind="transport",
            )
        self._record(result)
        return result
