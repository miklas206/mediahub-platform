import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mediahub import app_packages as packages
from mediahub.errors import DomainError

from scripts import app_package_fetch as fetch


def request(root):
    updater = SimpleNamespace(
        root=root,
        available=True,
        _host_capability=lambda key: True,
        status=lambda: {"state": "idle"},
    )
    svc = SimpleNamespace(
        platform_update=updater,
        setup=SimpleNamespace(require_complete=lambda: None),
        package_catalog=SimpleNamespace(approve=AsyncMock()),
    )
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(services=svc)))


def test_retry_preserves_existing_job_and_shows_its_state(tmp_path):
    req = request(tmp_path)
    answer = packages.queue(
        "mediaupload", packages.Selection(confirmedCatalog="a" * 64, location="movies"), req
    )["data"]
    assert packages.details("mediaupload", req)["data"]["operationId"] == answer["operationId"]
    with pytest.raises(DomainError):
        packages.queue(
            "video-downloader",
            packages.Selection(confirmedCatalog="a" * 64, location="videos"),
            req,
        )
    job = json.loads((tmp_path / "request.json").read_text())
    assert job["app"] == "mediaupload" and job["location"] == "movies"


def test_credentials_are_separate_and_read_once(tmp_path):
    req = request(tmp_path)
    (tmp_path / "first-login-mediaupload.json").write_text(
        json.dumps({"username": "fixture", "password": "synthetic"})
    )
    assert packages.details("mediaupload", req)["data"]["firstLogin"] is True
    response = packages.first_login("mediaupload", req)
    assert (
        json.loads(response.body)["data"]["username"] == "fixture"
        and response.headers["cache-control"] == "no-store"
    )
    with pytest.raises(DomainError):
        packages.first_login("mediaupload", req)


def test_host_catalog_and_checksum_failure_before_staging(tmp_path, monkeypatch):
    releases = json.loads(
        (Path(__file__).resolve().parents[1] / "scripts/app-package-releases.json").read_text()
    )
    assert set(releases) == set(fetch.APPS)
    monkeypatch.setattr(fetch, "fetch", lambda url, limit: b"incomplete-download")
    for app, approved in releases.items():
        monkeypatch.setattr(
            fetch, "signed_index", lambda app: {**releases[app], "minimumHub": "0.6.96"}
        )
        with pytest.raises(ValueError, match="checksum"):
            fetch.retrieve(app, tmp_path, approved, "0.6.96")
    assert list(tmp_path.iterdir()) == []


def test_signed_channel_rejects_a_changed_index(tmp_path, monkeypatch):
    # A correctly sized but unrelated signature must fail before any package is fetched.
    import base64

    invalid = {
        "app": "mediaupload",
        "version": "9.0.0",
        "signature": base64.b64encode(bytes(64)).decode(),
    }
    monkeypatch.setattr(fetch, "fetch", lambda url, limit: json.dumps(invalid).encode())
    with pytest.raises(ValueError, match="signature verification"):
        fetch.retrieve("mediaupload", tmp_path)


def test_install_check_failure_never_enqueues_a_package(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    req = request(tmp_path)
    check = AsyncMock(side_effect=DomainError("storage_operation_failed", "Mount media", 409))
    monkeypatch.setattr("mediahub.storage_control.host_request", check)
    selection = packages.Selection(confirmedCatalog="a" * 64, location="movies")
    with pytest.raises(DomainError):
        asyncio.run(packages.checked_queue("video-downloader", selection, req))
    assert not (tmp_path / "request.json").exists()
    check.side_effect = None
    asyncio.run(packages.checked_queue("video-downloader", selection, req))
    check.assert_awaited_with(
        req.app.state.services, "POST", "/install-check/video-downloader", {"location": "movies"}
    )
    assert json.loads((tmp_path / "request.json").read_text())["location"] == "movies"


def test_only_verified_counts_reach_the_admin(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    req = request(tmp_path)
    fn = AsyncMock(return_value={"running": 1, "waiting": 2, "title": "private"})
    monkeypatch.setattr("mediahub.storage_control.host_request", fn)
    assert asyncio.run(packages.video_activity(req))["data"] == {"running": 1, "waiting": 2}
    fn.assert_awaited_once_with(req.app.state.services, "GET", "/video-activity")
    for value in (True, -1, None, "3"):
        fn.return_value = {"running": 1, "waiting": value}
        with pytest.raises(DomainError):
            asyncio.run(packages.video_activity(req))
