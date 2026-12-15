import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest
from mediahub.gateway_evidence import check_local, tunnel_snapshot


@pytest.mark.parametrize(
    "target",
    [
        "https://cloud.example.invalid",
        "http://127.0.0.1",
        "http://169.254.169.254",
        "http://192.168.1.1/password",
        "http://a@10.0.0.1",
        "http://10.2.0.1?key=x",
        "https://192.168.1.2",
    ],
)
def test_local_checks_only_approved_addresses(monkeypatch, target):
    def unexpected(**opts):
        raise AssertionError("request should not run")

    monkeypatch.setattr(httpx, "AsyncClient", unexpected)
    assert not asyncio.run(check_local({"upstream": target}))


@pytest.mark.parametrize(
    "status,expected", [(200, True), (302, True), (401, True), (405, True), (502, False)]
)
def test_local_health_does_not_follow_redirects(monkeypatch, status, expected):
    original = httpx.AsyncClient
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, headers={"location": "http://127.0.0.1/"})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **opts: original(transport=httpx.MockTransport(handler), **opts),
    )
    assert asyncio.run(check_local({"upstream": "http://192.168.2.7:8080"})) is expected
    assert len(calls) == 1 and calls[0].method == "HEAD"


def test_existing_tunnels_are_separate_and_stale_status_expires():
    observed = {"id": "own", "connection": "healthy", "accountId": "private"}
    state = {
        "tunnels": [{"id": "own", "name": "media"}],
        "routes": [{"hostname": "app.example.invalid", "tunnelId": "own"}],
        "discovery": {
            "tunnels": [observed, {"id": "other", "connection": "healthy"}],
            "checkedAt": time.time(),
        },
    }
    monitor = SimpleNamespace(
        status_url="configured",
        cached={"checkedAt": time.time(), "connections": 0, "metricsReachable": True},
    )
    manager = SimpleNamespace(state=lambda: state)
    rows = tunnel_snapshot(manager, monitor)
    assert len(rows) == 2 and rows[0]["connected"] and rows[1]["connected"] is False
    assert rows[0]["hostnames"] == ["app.example.invalid"] and "private" not in str(rows)
    state["discovery"]["issues"] = [{"resource": "tunnels"}]
    assert tunnel_snapshot(manager, monitor)[0]["connected"] is None
    state["discovery"].update(issues=[], checkedAt=time.time() - 400)
    assert tunnel_snapshot(manager, monitor)[0]["connected"] is None
