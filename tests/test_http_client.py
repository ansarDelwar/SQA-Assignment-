from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Lock
from urllib.parse import unquote

import httpx
import pytest

from p2p_qa.client import ActionLimitExceeded, ApiClient
from p2p_qa.utils import exact_json_bytes, sanitize, validate_base_url


@pytest.mark.parametrize(
    "value",
    [
        "ftp://localhost",
        "http://user:password@localhost:8000",
        "http://localhost:8000/api",
        "http://localhost:8000?token=secret",
        "http://localhost:8000#fragment",
        "http://localhost:invalid",
        " http://localhost:8000",
    ],
)
def test_base_url_rejects_unsupported_components(value):
    with pytest.raises(ValueError):
        validate_base_url(value)


def test_nonlocal_origin_requires_explicit_opt_in():
    with pytest.raises(ValueError, match="allow-nonlocal"):
        validate_base_url("https://example.com")
    assert validate_base_url("https://example.com", allow_nonlocal=True) == "https://example.com"
    assert validate_base_url("http://127.0.0.1:8000") == "http://127.0.0.1:8000"
    assert validate_base_url("http://[::1]:8000") == "http://[::1]:8000"


@pytest.mark.parametrize(
    "path",
    [
        "https://evil.example/path",
        "//evil.example/path",
        "/\\evil.example/path",
        "/safe#https://evil.example",
        "/safe\nInjected: value",
    ],
)
def test_request_path_escape_is_blocked_before_budget_or_transport(path):
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        return httpx.Response(200)

    with ApiClient("http://localhost:8000", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError):
            client.request("GET", path)
        assert client.action_count == 0
        assert client.history == []
    assert calls == 0


def test_redirect_is_recorded_but_never_followed():
    requested = []

    def handler(request):
        requested.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://evil.example/collect"})

    with ApiClient("http://localhost:8000", transport=httpx.MockTransport(handler)) as client:
        result = client.request("GET", "/redirect")
    assert result.status_code == 302
    assert result.error_kind is None
    assert requested == ["http://localhost:8000/redirect"]


def test_request_response_url_and_error_evidence_are_sanitized():
    secret = "sk-supersecret123456"

    def handler(request):
        assert request.url.params["api_key"] == secret
        return httpx.Response(
            401,
            json={
                "Authorization": "Bearer abc.def.ghi",
                "detail": (
                    "password=hunter2 Basic dXNlcjpwYXNz "
                    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature"
                ),
            },
        )

    body = {"client_secret": secret, "message": f"api_key={secret}"}
    with ApiClient("http://localhost:8000", transport=httpx.MockTransport(handler)) as client:
        result = client.request("POST", f"/secure?api_key={secret}", json=body)
    evidence = repr(result)
    assert secret not in evidence
    assert "hunter2" not in evidence
    assert "dXNlcjpwYXNz" not in evidence
    assert "eyJhbGci" not in evidence
    assert "[REDACTED]" in unquote(result.url)
    assert result.status_code == 401
    assert result.error_kind is None


def test_decimal_request_and_response_precision_survive_exactly():
    amount = Decimal("1234567890.12345678901234567890")

    def handler(request):
        assert request.content == b'{"amount":1234567890.12345678901234567890}'
        return httpx.Response(200, content=b'{"amount":1234567890.12345678901234567890}')

    with ApiClient("http://localhost:8000", transport=httpx.MockTransport(handler)) as client:
        result = client.request("POST", "/money", json={"amount": amount})
    parsed = result.response_body["amount"]
    assert isinstance(parsed, Decimal)
    assert parsed == amount
    assert parsed.as_tuple() == amount.as_tuple()
    with pytest.raises(TypeError, match="binary floating-point"):
        exact_json_bytes({"amount": 0.1})
    with pytest.raises(ValueError, match="non-finite"):
        exact_json_bytes({"amount": Decimal("NaN")})


def test_transport_error_is_distinct_from_http_error_response():
    def failed_transport(request):
        raise httpx.ConnectError("api_key=transport-secret", request=request)

    with ApiClient("http://localhost:8000", transport=httpx.MockTransport(failed_transport)) as client:
        transport_result = client.request("GET", "/unavailable")
    assert transport_result.status_code is None
    assert transport_result.error_kind == "transport"
    assert "transport-secret" not in transport_result.error

    with ApiClient(
        "http://localhost:8000",
        transport=httpx.MockTransport(lambda request: httpx.Response(503, json={"detail": "unavailable"})),
    ) as client:
        http_result = client.request("GET", "/unavailable")
    assert http_result.status_code == 503
    assert http_result.error is None
    assert http_result.error_kind is None


def test_concurrent_requests_cannot_exceed_atomic_action_budget():
    call_lock = Lock()
    transport_calls = 0

    def handler(request):
        nonlocal transport_calls
        with call_lock:
            transport_calls += 1
        return httpx.Response(200, json={"ok": True})

    client = ApiClient(
        "http://localhost:8000",
        max_actions=7,
        transport=httpx.MockTransport(handler),
    )

    def make_request(index):
        try:
            return client.request("GET", f"/probe/{index}")
        except ActionLimitExceeded:
            return None

    try:
        with ThreadPoolExecutor(max_workers=20) as pool:
            results = list(pool.map(make_request, range(50)))
        assert sum(result is not None for result in results) == 7
        assert transport_calls == 7
        assert client.action_count == 7
        assert client.remaining_actions == 0
        assert len(client.history) == 7
        with pytest.raises(ActionLimitExceeded):
            client.request("GET", "/one-more")
        assert len(client.history) == 7
    finally:
        client.close()


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), True])
def test_invalid_timeouts_are_rejected(timeout):
    with pytest.raises(ValueError, match="timeout"):
        ApiClient("http://localhost:8000", timeout=timeout)


def test_recognizable_credentials_are_redacted_in_free_text():
    value = sanitize(
        "Authorization: Bearer abc.def api_key=secret password=hunter2 "
        "https://user:pass@example.com sk-abcdefghijk"
    )
    for secret in ("abc.def", "secret", "hunter2", "user:pass", "sk-abcdefghijk"):
        assert secret not in value
