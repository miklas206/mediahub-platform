import gzip

import pytest
from mediahub.errors import DomainError


def test_bootstrap_discloses_only_setup_status_and_authenticated_identity(client):
    response = client.get("/api/v1/auth/status?include_session=true")
    assert response.headers["cache-control"] == "no-store"
    state = response.json()["data"]
    assert state["needsSetup"] and state["user"] is None
    assert set(state) == {"needsSetup", "user", "defaultLanguage", "setupRequired"}
    svc = client.app.state.services
    svc.auth.create_admin("testadmin", "a-synthetic-password")
    assert not client.get("/api/v1/auth/status?include_session=true").json()["data"]["needsSetup"]
    login = client.post(
        "/api/v1/auth/login", json={"username": "testadmin", "password": "a-synthetic-password"}
    )
    assert login.status_code == 200
    assert (
        client.get("/api/v1/auth/status?include_session=true").json()["data"]["user"]
        == client.get("/api/v1/auth/me").json()["data"]
    )
    assert client.post(
        "/api/v1/auth/logout", headers={"X-MediaHub-CSRF": login.json()["data"]["csrf"]}
    ).is_success
    assert client.get("/api/v1/auth/status?include_session=true").json()["data"]["user"] is None


def test_bootstrap_does_not_convert_a_temporary_failure_to_signout(logged_in, monkeypatch):
    def offline(*args):
        raise DomainError("temporarily_unavailable", "Retry shortly", 503)

    monkeypatch.setattr(logged_in.app.state.services.auth, "authenticate", offline)
    r = logged_in.get("/api/v1/auth/status?include_session=true")
    assert r.status_code == 503 and r.json()["error"]["code"] == "temporarily_unavailable"


@pytest.mark.parametrize("ext", ["css", "js"])
def test_accept_encoding_and_cache_boundaries(tmp_path, client, ext):
    client.app.state.services.config.frontend_dir = tmp_path
    assets = tmp_path / "assets"
    assets.mkdir()
    contents = b"synthetic " * 250
    for name in ("index-D_hT-a12." + ext, "public." + ext):
        p = assets / name
        p.write_bytes(contents)
        p.with_name(name + ".gz").write_bytes(gzip.compress(contents))
    url = "/assets/index-D_hT-a12." + ext
    for accept, compressed in [
        ("gzip", True),
        ("br, gzip;q=0.3", True),
        ("gzip;q=0, *", False),
        ("br", False),
        ("identity", False),
        ("gzip;q=oops", False),
    ]:
        response = client.get(url, headers={"Accept-Encoding": accept})
        assert response.content == contents
        assert ("gzip" == response.headers.get("content-encoding")) == compressed
        assert (
            "immutable" in response.headers["cache-control"]
            and "Accept-Encoding" in response.headers["vary"]
        )
        assert ("javascript" if ext == "js" else "css") in response.headers["content-type"]
    response = client.get(url, headers={"Range": "bytes=0-8", "Accept-Encoding": "gzip"})
    assert response.status_code == 206 and response.content == contents[:9]
    (tmp_path / "index.html").write_text("<html>")
    for path in ("/", "/settings", "/index.html", "/assets/public." + ext):
        assert client.get(path).headers["cache-control"] == "no-cache"
    assert client.get("/assets/gone-D_hT-a12.js").status_code == 404
    assert (
        client.get("/api/v1/auth/status?include_session=true").headers["cache-control"]
        == "no-store"
    )


def test_home_bootstrap_has_the_local_registry_without_probes(logged_in, monkeypatch):
    svc = logged_in.app.state.services

    async def offline(*args):
        pytest.fail("The first app grid must not wait on a remote health check")

    monkeypatch.setattr(svc.apps, "health", offline)
    response = logged_in.get("/api/v1/catalog?include_apps=true")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["apps"] == logged_in.get("/api/v1/apps?include_health=false").json()["data"]
    assert data["catalog"] == logged_in.get("/api/v1/catalog").json()["data"]
    assert response.headers["cache-control"] == "no-store"


def test_home_bootstrap_requires_sign_in(client):
    assert client.get("/api/v1/catalog?include_apps=true").status_code == 401
