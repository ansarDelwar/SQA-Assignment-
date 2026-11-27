from __future__ import annotations

import json

import httpx

from p2p_qa.runner import execute


def test_stress_seed_is_reproducible_and_counts_reconcile(mock_p2p_transport):
    first = execute(
        "http://localhost:8000",
        mode="stress",
        transport=mock_p2p_transport,
        max_actions=120,
        stress_count=8,
        seed=41,
        confirm_stress_target=True,
    )
    # pytest creates a new stateful transport only per fixture invocation, so compare
    # generation with a second isolated fixture-shaped instance via its factory.
    from tests.conftest import mock_p2p_transport as fixture_factory

    second = execute(
        "http://localhost:8000",
        mode="stress",
        transport=fixture_factory.__wrapped__(),
        max_actions=120,
        stress_count=8,
        seed=41,
        confirm_stress_target=True,
    )
    assert [item.inputs for item in first.stress.outcomes] == [item.inputs for item in second.stress.outcomes]
    assert first.stress.started == sum(
        (first.stress.completed, first.stress.incomplete, first.stress.uncertain, first.stress.errored, first.stress.violated)
    )
    assert first.stress.requested == first.stress.scenarios == 8


def test_stress_requires_explicit_disposable_target_confirmation(mock_p2p_transport):
    report = execute(
        "http://localhost:8000",
        mode="stress",
        transport=mock_p2p_transport,
        stress_count=2,
    )
    assert report.stress.executed is False
    assert "confirmation" in report.stress.skip_reason.lower()
    assert "stress" in report.summary.skipped


def test_stress_budget_exhaustion_retains_partial_scenario(mock_p2p_transport):
    report = execute(
        "http://localhost:8000",
        mode="stress",
        transport=mock_p2p_transport,
        max_actions=7,
        stress_count=10,
        seed=1,
        confirm_stress_target=True,
    )
    assert report.stress.requested == 10
    assert report.stress.started == 1
    assert report.stress.incomplete == 1
    assert report.stress.completed == report.stress.violated == 0
    assert report.stress.evidence
    assert "maximum action count 7 reached" in report.stress.limitations


def test_happy_path_rejects_successful_http_with_unbalanced_business_result(mock_p2p_transport):
    def handler(request: httpx.Request) -> httpx.Response:
        response = mock_p2p_transport.handle_request(request)
        if request.method == "POST" and request.url.path.endswith("/approve") and response.status_code == 200:
            data = json.loads(response.content)
            data["journal"]["lines"][1]["credit"] = "19.99"
            return httpx.Response(200, json=data)
        return response

    report = execute(
        "http://localhost:8000",
        mode="happy",
        transport=httpx.MockTransport(handler),
        max_actions=50,
    )
    assert report.happy_path.status == "FAIL"
    assert report.summary.overall_status == "FAIL"
