import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from mediahub import app_packages, package_runtime
from mediahub.errors import DomainError
from test_app_packages import request


def install(tmp_path, app, running=True, health="healthy"):
    req = request(tmp_path)
    svc = req.app.state.services
    svc.config = SimpleNamespace(base_url="https://192.168.1.3:18765", agent_ca_file=None)
    name, project, service, port = package_runtime.SERVICES[app]
    svc.managed_apps = SimpleNamespace(
        docker=AsyncMock(
            return_value={
                "Config": {
                    "Labels": {
                        "com.docker.compose.project": project,
                        "com.docker.compose.service": service,
                    }
                },
                "State": {"Running": running, "Health": {"Status": health}},
            }
        )
    )
    origin = f"https://192.168.1.3:{port}"
    path = tmp_path / f"package-{app}.json"
    path.write_text(json.dumps({"state": "succeeded", "url": origin, "password": "private"}))
    return req, svc.managed_apps.docker, path, origin


@pytest.mark.parametrize("app", list(package_runtime.SERVICES))
def test_stopped_container_overrides_success(tmp_path, monkeypatch, app):
    req, _, _, _ = install(tmp_path, app, running=False)
    contact = AsyncMock()
    monkeypatch.setattr(package_runtime, "contact", contact)
    data = asyncio.run(app_packages.package_details(app, req))["data"]
    assert data["state"] == "succeeded" and data["installed"]
    assert data["running"] is False and data["ready"] is False and not data["url"]
    assert "password" not in data
    contact.assert_not_called()


@pytest.mark.parametrize(
    "app,health,status,challenge,ready",
    [
        ("video-downloader", "healthy", 200, None, True),
        ("video-downloader", "healthy", 503, None, False),
        ("video-downloader", "healthy", 302, None, False),
        ("video-downloader", "starting", 200, None, False),
        ("mediaupload", "healthy", 401, 'Basic realm="MediaUpload"', True),
        ("mediaupload", "unhealthy", 401, 'Basic realm="MediaUpload"', False),
        ("mediaupload", "healthy", 401, 'Basic realm="Other"', False),
        ("mediaupload", "healthy", 200, None, False),
    ],
)
def test_actual_contact(tmp_path, monkeypatch, app, health, status, challenge, ready):
    req, _, _, origin = install(tmp_path, app, health=health)
    calls = []

    def handler(request):
        calls.append(str(request.url))
        assert not request.headers.get("authorization")
        return httpx.Response(
            status,
            json={"status": "ok"},
            headers={"www-authenticate": challenge} if challenge else {},
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        package_runtime.httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(handler), **kw),
    )
    data = asyncio.run(app_packages.package_details(app, req))["data"]
    assert calls == [origin + "/healthz"]
    assert data["running"] and data["ready"] is ready
    assert data["url"] == (origin if ready else None)


def test_failed_update_cannot_erase_a_working_installation(tmp_path, monkeypatch):
    req, docker, path, origin = install(tmp_path, "video-downloader")
    path.write_text('{"state":"failed"}')
    probe = AsyncMock(return_value=True)
    monkeypatch.setattr(package_runtime, "contact", probe)

    def read():
        return asyncio.run(app_packages.package_details("video-downloader", req))["data"]

    assert read()["ready"] and read()["state"] == "failed"
    probe.reset_mock()
    path.write_text(json.dumps({"state": "succeeded", "url": origin + "/untrusted"}))
    assert read()["ready"] is None
    docker.return_value = None
    assert read()["installed"] is False
    docker.side_effect = DomainError("runtime_unavailable", "offline", 503)
    assert read()["running"] is None and read()["ready"] is None
    probe.assert_not_called()


def test_fresh_uninstalled_and_foreign_container_never_probed(tmp_path, monkeypatch):
    req, docker, path, _ = install(tmp_path, "mediaupload")
    path.unlink()
    docker.return_value["Config"]["Labels"]["com.docker.compose.project"] = "foreign"
    probe = AsyncMock()
    monkeypatch.setattr(package_runtime, "contact", probe)
    data = asyncio.run(app_packages.package_details("mediaupload", req))["data"]
    assert not data["installed"] and data["ready"] is None
    probe.assert_not_called()
