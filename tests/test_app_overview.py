import json
import time

import httpx
from mediahub.db import Setting
from sqlalchemy import select
from test_sso import configure


def test_overview_uses_short_lived_scoped_grant_and_cleans_it_up(logged_in, monkeypatch):
    configure(logged_in)
    svc = logged_in.app.state.services
    observed = []

    async def handler(request):
        assert str(request.url) == "https://seed.example/api/hub/overview"
        with svc.sessions() as db:
            grants = db.scalars(select(Setting).where(Setting.key.like("sso:session:%"))).all()
            assert len(grants) == 1
            assert grants[0].value["scope"] == "overview"
            assert grants[0].value["expires"] <= time.time() + 30
        observed.append(request.headers["authorization"])
        return httpx.Response(200, json={"checkedAt": time.time(), "ready": True, "torrents": []})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "mediahub.mediaseed_api.httpx.AsyncClient",
        lambda **kwargs: original(**{**kwargs, "transport": httpx.MockTransport(handler)}),
    )
    response = logged_in.get("/api/v1/app-overview")
    assert response.status_code == 200
    assert response.json()["data"]["mediaseed"]["status"] == "ok"
    assert response.json()["data"]["mediavpn"]["status"] == "not_configured"
    assert len(observed) == 1
    assert observed[0] not in json.dumps(response.json())
    with svc.sessions() as db:
        assert not db.scalars(select(Setting).where(Setting.key.like("sso:session:%"))).all()


def test_denied_app_never_requested(logged_in, monkeypatch):
    configure(logged_in)
    own = logged_in.get("/api/auth/me").json()["data"]["id"]
    logged_in.put(
        f"/api/users/{own}",
        json={"username": "tester", "appRoles": {"org.mediahub.mediaseed": "denied"}},
    ).raise_for_status()

    def no_client(**kwargs):
        raise AssertionError("Denied app must not receive a request")

    monkeypatch.setattr("mediahub.mediaseed_api.httpx.AsyncClient", no_client)
    assert logged_in.get("/api/v1/app-overview").json()["data"]["mediaseed"]["status"] == "denied"


def test_overview_needs_hub_login(client):
    assert client.get("/api/v1/app-overview").status_code == 401


def test_failed_app_does_not_keep_grants_or_claim_healthy(logged_in, monkeypatch):
    configure(logged_in)

    async def failed(request):
        raise httpx.ConnectError("Synthetic offline app")

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "mediahub.mediaseed_api.httpx.AsyncClient",
        lambda **kwargs: original(**{**kwargs, "transport": httpx.MockTransport(failed)}),
    )
    response = logged_in.get("/api/v1/app-overview").json()["data"]
    assert response["mediaseed"] == {"status": "unavailable"}
    with logged_in.app.state.services.sessions() as db:
        assert not db.scalars(select(Setting).where(Setting.key.like("sso:session:%"))).all()


def test_seed_status_distinguishes_empty_queue_unavailable_client_and_unknown(
    logged_in, monkeypatch
):
    configure(logged_in)
    svc = logged_in.app.state.services
    svc.config.operator_app_urls["org.mediahub.mediaseed"] = "https://192.168.1.3:18800"
    snapshot = {"checkedAt": time.time(), "ready": True, "torrents": None}

    def handler(request):
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "healthy", "version": "0.1.47"})
        assert request.url.path == "/api/hub/overview" and request.headers["authorization"]
        return httpx.Response(200, json=snapshot)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw)
    )

    def status():
        data = logged_in.get("/api/v1/mediaseed/status").json()["data"]
        assert data["available"] and "torrents" not in data
        return data

    assert status()["clientAvailable"] is False
    snapshot.update(torrents=[], ready=False)
    assert status()["clientAvailable"] is True and status()["downloadsEnabled"] is False
    snapshot.update(torrents=[{"name": "private"}], ready=True)
    assert status()["downloadsEnabled"] is True
    snapshot.update(checkedAt=1)
    assert status()["clientAvailable"] is None
    with svc.sessions() as db:
        assert not db.scalars(select(Setting).where(Setting.key.like("sso:session:%"))).all()


def test_saved_domain_only_changes_browser_link(logged_in, monkeypatch):
    configure(logged_in)
    package = "org.mediahub.mediaseed"
    config = logged_in.app.state.services.config
    local = "https://192.168.1.50:18800"
    public = "https://seed.example.com"
    config.sso_app_urls[package] = local
    config.operator_app_urls[package] = local
    logged_in.put(
        "/api/v1/app-settings/" + package, json={"externalUrl": public}
    ).raise_for_status()
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "healthy", "version": "0.1.47"})
        assert request.headers["authorization"].startswith("Bearer ")
        return httpx.Response(200, json={"checkedAt": time.time(), "ready": True, "torrents": []})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw)
    )
    status = logged_in.get("/api/v1/mediaseed/status").json()["data"]
    assert status["openUrl"] == public + "/auth/hub/start"
    assert status["clientAvailable"] is True
    assert logged_in.get("/api/v1/app-overview").json()["data"]["mediaseed"]["status"] == "ok"
    assert calls == [local + "/healthz", local + "/api/hub/overview", local + "/api/hub/overview"]
