"""Selected libraries stay on their approved mounts and access requires an app grant."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from xml.etree import ElementTree

import httpx
import pytest
from mediahub.apps.library import AgentLibraryRequest, LibraryRequest, fingerprint
from mediahub.errors import DomainError
from mediahub.library import seed_sources, upload_sources
from pydantic import ValidationError
from test_sso import authorize, configure

from agent.library import JellyfinIndex, PlexIndex, choices, execute

ROOT = "/host/media/synthetic"
PLEX = "/media/movies/1"
SOURCE = {"location": "movies", "root": fingerprint(ROOT)}
FILM = "Skagen (2026)/Skagen (2026).mp4"


def row(service, path, writable=True):
    return {
        "State": {"Running": True},
        "Config": {"Labels": {"com.docker.compose.service": service}},
        "Mounts": [
            {
                "Source": path,
                "Destination": "/downloads/media/movies",
                "Type": "bind",
                "RW": writable,
            }
        ],
    }


def request(provider="plex", **kw):
    return AgentLibraryRequest(provider=provider, sources=[SOURCE], **kw)


@pytest.mark.parametrize(
    "file",
    ["x.srt", "../a.mp4", "/root/a.mp4", "dir//b.mkv", "a\\b.mkv", ".staging/a.mp4", "a\n.avi"],
)
def test_relative_video_only(file):
    with pytest.raises(ValidationError):
        request(action="scan", choice="a" * 64, file=file)


def test_mount_fingerprint_and_library_intersection():
    source = request().sources[0]
    entry = {
        "name": "Film",
        "id": "1",
        "type": "movie",
        "revision": "rev",
        "locations": [PLEX + "/Familie"],
    }
    mounts = {PLEX: ROOT}
    selected = choices("plex", [source], mounts, [entry])
    choice, identifier = next(iter(selected.values()))
    assert choice["folder"] == "Familie" and identifier == "1"
    assert ROOT not in str(choice) and SOURCE["root"] not in str(choice)
    assert not choices("plex", [source], {PLEX: ROOT + "-other"}, [entry])
    assert not choices("plex", [source], mounts, [dict(entry, locations=[PLEX + "/../evil"])])
    source.prefix = "MediaUpload"
    assert not choices("plex", [source], mounts, [entry])
    choice, _ = next(
        iter(choices("plex", [source], mounts, [dict(entry, locations=[PLEX])]).values())
    )
    assert choice["folder"] == "" and choice["path"] == PLEX + "/MediaUpload"


def test_reject_changed_bind_or_missing_application():
    app = row("app", ROOT)
    other = row("qbittorrent", ROOT + "2")
    client = row("qbittorrent", ROOT)
    assert len(seed_sources([app, client])) == 1
    assert not seed_sources([app, other])
    assert not seed_sources([app, app, client])
    assert not seed_sources([row("app", ROOT, False), client])
    assert not seed_sources([app, client, other])


def test_library_is_administrator_session_only_and_forwards_no_host_paths(logged_in, monkeypatch):
    client = logged_in
    configure(client)
    token = client.post("/api/v1/sso/exchange", json=authorize(client)).json()["data"]["token"]
    svc = client.app.state.services
    fake = SimpleNamespace(
        trusted_transport=True, request=AsyncMock(return_value={"state": "ready", "libraries": []})
    )
    monkeypatch.setattr(svc.hosts, "client", lambda host: fake)
    monkeypatch.setattr(
        svc.managed_apps,
        "containers",
        AsyncMock(return_value=[row("app", ROOT), row("qbittorrent", ROOT)]),
    )
    url = "https://127.0.0.1:18765/api/v1/sso/libraries/mediaseed"
    assert client.post(url, json={"provider": "plex"}).status_code == 401
    headers = {"Authorization": "Bearer " + token}
    assert (
        client.post(
            url, headers=headers, json={"provider": "plex", "sources": [SOURCE]}
        ).status_code
        == 422
    )
    r = client.post(url, headers=headers, json={"provider": "plex"})
    assert r.status_code == 200, r.text
    data = fake.request.await_args.args[-1]
    assert data["sources"][0]["root"] == SOURCE["root"] and ROOT not in json.dumps(data)
    fake.request.return_value = {"configured": True, "key": "must-not-leak"}
    settings = "/api/v1/container-apps/jellyfin/library-key"
    assert client.get(settings).status_code == 403
    settings = "https://127.0.0.1:18765" + settings
    response = client.get(settings)
    assert response.json()["data"] == {"configured": True}, response.text
    fake.request.assert_awaited_with("GET", "/v1/library/key")
    assert client.post("/api/auth/logout").status_code == 200
    assert client.get(settings).status_code == 401
    assert client.post(url, headers=headers, json={"provider": "plex"}).status_code == 401


def test_independent_gateway_scope_and_pinned_mount(tmp_path):
    service = "c" * 64
    (tmp_path / "mediaupload-library.sha256").write_text(fingerprint(service))
    app = row("app", ROOT + "/MediaUpload")
    app["Config"]["Labels"]["com.docker.compose.project"] = "mediahub-mediaupload"
    app["Mounts"][0]["Destination"] = "/exports/library"
    svc = SimpleNamespace(
        platform_update=SimpleNamespace(root=tmp_path),
        managed_apps=SimpleNamespace(docker=AsyncMock(return_value=app)),
    )
    req = SimpleNamespace(headers={"authorization": "Bearer bad"})
    with pytest.raises(DomainError):
        asyncio.run(upload_sources(svc, req))
    req.headers["authorization"] = "Bearer " + service
    result = asyncio.run(upload_sources(svc, req))
    assert result[0].prefix == "MediaUpload" and result[0].root == SOURCE["root"]
    app["Mounts"][0]["RW"] = False
    assert not asyncio.run(upload_sources(svc, req))


def test_plex_resolves_one_section_and_one_part(tmp_path):
    sections = ElementTree.fromstring(
        f'<MediaContainer><Directory key="3" type="movie" title="Familie"><Location path="{PLEX}"/></Directory></MediaContainer>'
    )
    files = ElementTree.fromstring(
        f'<MediaContainer><Video><Media><Part file="{PLEX}/{FILM}" /></Media></Video></MediaContainer>'
    )
    calls = []

    async def get(policy, endpoint, params=None):
        calls.append(endpoint)
        if endpoint.endswith("/all"):
            return files
        return sections

    control = SimpleNamespace(
        plex_get=get,
        inspect=AsyncMock(return_value={"State": {"Running": True}}),
        policy=lambda: SimpleNamespace(
            mounts=[SimpleNamespace(source=ROOT, target=PLEX, readOnly=True)]
        ),
        storage_verified=AsyncMock(return_value=True),
    )
    index = PlexIndex(SimpleNamespace(control=control, state_dir=tmp_path))
    result = asyncio.run(execute(index, request()))
    data = {"choice": result["libraries"][0]["id"], "file": FILM}
    assert asyncio.run(execute(index, request(action="scan", **data)))["state"] == "requested"
    assert calls[-1] == "/library/sections/3/refresh"
    assert asyncio.run(execute(index, request(action="check", **data)))["state"] == "found"
    data["file"] = "Other/Skagen (2026).mp4"
    assert asyncio.run(execute(index, request(action="check", **data)))["state"] == "pending"
    sections[0].set("title", "New name")
    assert asyncio.run(execute(index, request(action="scan", **data)))["state"] == "changed"
    assert calls.count("/library/sections/3/refresh") == 1
    control.storage_verified = AsyncMock(return_value=False)
    assert asyncio.run(execute(index, request()))["state"] == "storage"


def test_jellyfin_verified_credentials_and_explicit_full_scan(tmp_path, monkeypatch):
    key = "qa" * 22
    admin = {
        "State": {"Running": True},
        "Mounts": [
            {"Destination": "/config", "Source": "/config"},
            {"Source": ROOT, "Destination": "/movies", "RW": False, "Type": "bind"},
        ],
    }
    apps = SimpleNamespace(
        state_dir=tmp_path,
        record=lambda _: {"name": "mediahub-jellyfin", "url": "http://10.0.0.1:8096"},
        request=AsyncMock(return_value=admin),
        verify=lambda *_: None,
        policy=lambda: SimpleNamespace(bindAddress="10.0.0.1"),
        storage_control=SimpleNamespace(storage_verified=AsyncMock(return_value=True)),
    )
    seen = []

    def handler(req):
        assert key in req.headers["Authorization"] and key not in str(req.url)
        assert req.url.host == "10.0.0.1"
        seen.append((req.url.path, json.loads(req.content) if req.content else None))
        if req.url.path.endswith("VirtualFolders"):
            return httpx.Response(
                200,
                json=[
                    {
                        "Name": "Film",
                        "ItemId": "1",
                        "CollectionType": "movies",
                        "Locations": ["/movies"],
                    }
                ],
            )
        if req.url.path == "/Items":
            assert req.url.params["ParentId"] == "1"
            return httpx.Response(
                200, json={"Items": [{"Path": "/movies/" + FILM}], "TotalRecordCount": 1}
            )
        return httpx.Response(204)

    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw)
    )
    index = JellyfinIndex(apps)

    def run(**kw):
        return asyncio.run(execute(index, request("jellyfin", **kw)))

    assert run()["state"] == "key"
    assert asyncio.run(index.configure(key))["configured"]
    assert key.encode() not in next(tmp_path.rglob("*.sealed")).read_bytes()
    options = run()
    assert key not in str(options)
    body = {"choice": options["libraries"][0]["id"], "file": FILM}
    assert run(action="scan", **body)["state"] == "requested"
    assert seen[-1][1]["Updates"][-1]["Path"] == "/movies/" + FILM
    assert all(url != "/Library/Refresh" for url, _ in seen)
    assert run(action="check", **body)["state"] == "found"
    assert run(action="jellyfin-all", **body)["state"] == "requested"
    assert seen[-1][0] == "/Library/Refresh"
    admin["State"]["Running"] = False
    assert run()["state"] == "stopped"
    with pytest.raises(ValidationError):
        LibraryRequest(provider="plex", action="jellyfin-all", **body)
