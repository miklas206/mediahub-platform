import asyncio
import base64
import copy
import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from mediahub import app_packages
from mediahub import package_catalog as catalogs
from mediahub.errors import DomainError
from test_app_packages import request

from scripts import app_package_fetch as fetch
from scripts.platform_update_host import HostUpdater


@pytest.fixture
def channel(tmp_path):
    clock = [1900000000]
    private = Ed25519PrivateKey.generate()
    key = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    template = json.loads(catalogs.BUNDLED.read_bytes())
    template.pop("signature")
    template["keyId"] = hashlib.sha256(key).hexdigest()[:16]
    template["sequence"] = 100
    template["publishedAt"] = clock[0] - 1000

    def sign(**changes):
        body = {**copy.deepcopy(template), **changes}
        signature = private.sign(catalogs.canonical(body))
        return {**body, "signature": base64.b64encode(signature).decode()}

    base = tmp_path / "base"
    base.write_bytes(catalogs.canonical(sign()))
    remote = AsyncMock(return_value=sign(sequence=101))

    def reader():
        return catalogs.PackageCatalog(
            tmp_path, key=key, bundled=base, download_catalog=remote, clock=lambda: clock[0]
        )

    return reader, remote, sign, clock


def test_embedded_catalog_matches_installer_and_release_pins(tmp_path):
    assert catalogs.KEY == fetch.RELEASE_KEY
    catalog = catalogs.PackageCatalog(tmp_path)
    assert catalog.state == "bundled" and catalog.verified_at is None
    local = json.loads((Path(fetch.__file__).parent / "app-package-releases.json").read_text())
    assert set(local) == set(catalog.entries()) == set(fetch.APPS) == set(catalogs.APPS)
    for app, item in catalog.entries().items():
        assert local[app].items() <= item.items()
    assert not any(row["eligible"] for row in catalog.status(True)["apps"])


def test_online_offline_restart_and_return(channel):
    reader, remote, _, clock = channel
    c = reader()
    asyncio.run(c.refresh())
    first = c.status(True)
    assert first["state"] == "online" and first["sequence"] == 101
    assert all(r["eligible"] for r in first["apps"])
    assert not any(r["eligible"] for r in c.status(False)["apps"])
    assert not c.path.stat().st_mode & 0o077
    original = c.path.read_bytes()
    asyncio.run(c.refresh())
    assert remote.await_count == 1
    clock[0] += catalogs.FRESH
    assert c.status(True)["state"] == "cached"
    c = reader()
    remote.side_effect = httpx.ConnectError("unavailable")
    asyncio.run(c.refresh())
    second = c.status(True)
    assert second["state"] == "offline" and second["source"] == "cached"
    assert (
        first["verifiedAt"] == second["verifiedAt"] and second["checkedAt"] > second["verifiedAt"]
    )
    assert c.path.read_bytes() == original and not any(r["eligible"] for r in second["apps"])
    with pytest.raises(DomainError, match="fresh signed"):
        asyncio.run(c.approve("mediaupload", first["digest"], True))
    remote.side_effect = None
    asyncio.run(c.refresh(force=True))
    assert c.status(True)["state"] == "online"
    assert c.status(True)["verifiedAt"] == clock[0]


@pytest.mark.parametrize(
    "reason",
    [
        "signature",
        "key",
        "shape",
        "removed",
        "changed",
        "lower",
        "duplicate",
        "future",
        "zero",
        "schema",
        "minimum",
        "owner",
        "replay",
        "format",
        "other",
    ],
)
def test_invalid_publication_keeps_last_authenticated_catalog(channel, reason):
    reader, remote, sign, clock = channel
    c = reader()
    asyncio.run(c.refresh())
    initial = c.path.read_bytes()
    rows = sign()["apps"]
    payload = sign(sequence=102)
    if reason == "signature":
        payload["signature"] = base64.b64encode(bytes(64)).decode()
    if reason == "key":
        payload = sign(keyId="b" * 16, sequence=102)
    if reason == "shape":
        payload = sign(sequence=102, url="https://invalid.example")
    if reason == "removed":
        payload = sign(sequence=102, apps=[])
    if reason == "changed":
        rows[0]["sha256"] = "1" * 64
        payload = sign(sequence=102, apps=rows)
    if reason == "lower":
        rows[0]["version"] = "0.0.1"
        payload = sign(sequence=102, apps=rows)
    if reason == "duplicate":
        payload = sign(sequence=102, apps=rows + rows[:1])
    if reason == "future":
        payload = sign(sequence=102, publishedAt=clock[0] + 3700)
    if reason == "zero":
        payload = sign(sequence=True)
    if reason == "schema":
        payload = sign(sequence=102, schema="unknown")
    if reason == "minimum":
        rows[0]["minimumInstaller"] = False
        payload = sign(sequence=102, apps=rows)
    if reason == "owner":
        rows[0]["app"] = "../../other"
        payload = sign(sequence=102, apps=rows)
    if reason == "replay":
        payload = sign()
    if reason == "format":
        payload["signature"] = {}
    if reason == "other":
        payload = sign(sequence=101, publishedAt=clock[0] - 5)
    remote.return_value = payload
    asyncio.run(c.refresh(force=True))
    assert c.status(True)["state"] == "rejected"
    assert c.path.read_bytes() == initial
    assert c.status(True)["sequence"] == 101 and c.source == "cached"
    assert not any(r["eligible"] for r in c.status(True)["apps"])
    with pytest.raises(DomainError):
        asyncio.run(c.approve("mediaupload", c.digest, True))


@pytest.mark.parametrize("kind", ["hub", "installer", "unknown", "downgrade", "invalid-installed"])
def test_verified_but_unsupported_package_is_read_only(channel, kind):
    reader, remote, sign, _ = channel
    c = reader()
    rows = sign()["apps"]
    row = rows[0]
    row["version"] = "1.2.3"
    installed = {}
    if kind == "hub":
        row["minimumHub"] = "90.0.0"
    if kind == "installer":
        row["minimumInstaller"] = 30
    if kind == "unknown":
        row["app"] = "unknown"
    if kind == "downgrade":
        installed[row["app"]] = "99.0.0"
    if kind == "invalid-installed":
        installed[row["app"]] = "other"
    remote.return_value = sign(sequence=102, apps=rows)
    asyncio.run(c.refresh())
    status = c.status(True, installed)
    assert status["state"] == "online" and not status["apps"][0]["eligible"]
    assert status["apps"][1]["eligible"]
    with pytest.raises(DomainError, match="compatible"):
        asyncio.run(c.approve(row["app"], c.digest, True, installed))


@pytest.mark.parametrize("mode", ["offline", "changed", "tampered", "ok"])
def test_queue_binds_exact_catalog_before_storage_or_install(channel, tmp_path, monkeypatch, mode):
    reader, remote, sign, _ = channel
    c = reader()
    req = request(tmp_path)
    req.app.state.services.package_catalog = c
    asyncio.run(c.refresh())
    check = AsyncMock()
    monkeypatch.setattr("mediahub.storage_control.host_request", check)
    selected = app_packages.Selection(confirmedCatalog=c.digest, location="movies")
    if mode == "offline":
        remote.side_effect = TimeoutError()
    if mode == "changed":
        remote.return_value = sign(sequence=102)
    if mode == "tampered":
        remote.return_value = {**sign(sequence=102), "signature": "x"}
    result = app_packages.checked_queue("mediaupload", selected, req)
    path = tmp_path / "request.json"
    if mode == "ok":
        assert asyncio.run(result)["data"]["state"] == "queued"
        assert json.loads(path.read_text())["confirmedCatalog"] == selected.confirmedCatalog
        assert check.await_count == 1
    else:
        with pytest.raises(DomainError):
            asyncio.run(result)
        assert not path.exists() and not check.called


def test_untrusted_cache_and_link_never_overwrite_another_file(channel, tmp_path):
    reader, _, _, _ = channel
    c = reader()
    asyncio.run(c.refresh())
    cache = json.loads(c.path.read_bytes())
    cache["catalog"]["apps"][0]["sha256"] = "0" * 64
    c.path.write_bytes(catalogs.canonical(cache))
    assert reader().state == "rejected"
    c.path.unlink()
    real = tmp_path / "keep"
    real.write_text("unchanged")
    c.path.symlink_to(real)
    c = reader()
    assert c.state == "rejected"
    asyncio.run(c.refresh())
    assert c.state == "rejected" and real.read_text() == "unchanged"


def test_installer_rejects_mutation_and_wrong_approval_before_archive(tmp_path, monkeypatch):
    c = catalogs.PackageCatalog(tmp_path)
    raw = catalogs.BUNDLED.read_bytes()
    urls = []

    def download(url, limit):
        urls.append(url)
        assert url == catalogs.URL
        return raw

    monkeypatch.setattr(fetch, "fetch", download)
    app = "mediaupload"
    row = fetch.reviewed_entry(app, c.digest, "0.6.115")
    assert row["version"] == c.entries()[app]["version"]
    for digest, hub in [("0" * 64, "0.6.115"), (c.digest, "0.1.0")]:
        with pytest.raises(ValueError):
            fetch.reviewed_entry(app, digest, hub)
    monkeypatch.setattr(fetch, "signed_index", lambda app: {**row, "sourceCommit": "f" * 40})
    with pytest.raises(ValueError, match="differs from"):
        fetch.retrieve(app, tmp_path, reviewed=row)
    assert len(urls) == 3 and not list(tmp_path.iterdir())


def test_host_requires_exact_approval_and_passes_as_data(tmp_path, monkeypatch):
    import stat
    from types import SimpleNamespace

    u = HostUpdater(tmp_path)
    u.updates.mkdir(exist_ok=True)
    files = {
        tmp_path / name
        for name in ("app_package_host.py", "app_package_fetch.py", "app-package-releases.json")
    }
    original = Path.lstat
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda p: (
            SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=0) if p in files else original(p)
        ),
    )
    calls = []
    u.command = lambda *args: calls.append(args)
    request = {
        "app": "mediaupload",
        "action": "app_package",
        "operationId": "3" * 32,
        "location": "test",
    }
    for extra in (
        {},
        {"confirmedCatalog": "--help"},
        {"confirmedCatalog": "a" * 64, "source": "other"},
    ):
        with pytest.raises(ValueError):
            u._app_package({**request, **extra})
    assert not calls
    value = {**request, "confirmedCatalog": "1" * 64, "libraryLocation": "movies"}
    (u.updates / "request.json").write_text(json.dumps(value))
    u._app_package(value)
    assert len(calls) == 1 and calls[0][-2:] == ("--confirmed-catalog", "1" * 64)


def test_catalog_admin_csrf_and_authentication(logged_in, channel, monkeypatch):
    from mediahub.db import User
    from sqlalchemy import select

    svc = logged_in.app.state.services
    reader, _, _, _ = channel
    svc.package_catalog = reader()
    monkeypatch.setattr(svc.setup, "require_complete", lambda: None)
    base = "/api/v1/app-packages/catalog"
    assert logged_in.get(base).json()["data"]["source"] == "bundled"
    assert logged_in.post(base + "/refresh", headers={"X-MediaHub-CSRF": "bad"}).status_code == 403
    assert logged_in.post(base + "/refresh").json()["data"]["state"] == "online"
    assert (
        logged_in.post("/api/v1/app-packages/mediaupload", json={"location": "library"}).status_code
        == 422
    )
    with svc.sessions.begin() as db:
        db.scalar(select(User).where(User.username == "tester")).role = "user"
    assert logged_in.get(base).status_code == 403
    assert logged_in.post(base + "/refresh").status_code == 403
    logged_in.post("/api/auth/logout")
    assert logged_in.get(base).status_code == 401


def test_rejected_package_download_never_starts_first_login(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    monkeypatch.syspath_prepend(str(Path(fetch.__file__).parent))
    from scripts import app_package_host as installer

    (tmp_path / "installed-version").write_text("0.6.115")
    storage = Mock()
    storage.policy.return_value = {"lan": "192.168.1.15"}
    storage.locations.return_value = [
        {"id": "movies", "ready": True, "source": str(tmp_path / "movies")}
    ]
    monkeypatch.setattr(installer, "StorageHost", lambda _: storage)
    packages = tmp_path / "app-packages"
    original = Path.stat

    def installed(path, *args, **kwargs):
        info = original(path, *args, **kwargs)
        if path == packages:
            return SimpleNamespace(st_uid=0, st_mode=info.st_mode)
        return info

    monkeypatch.setattr(Path, "stat", installed)
    monkeypatch.setattr(installer, "reviewed_entry", Mock(return_value={"app": "video-downloader"}))
    downloader = Mock(side_effect=ValueError("Package checksum mismatch"))
    monkeypatch.setattr(installer, "retrieve", downloader)
    with pytest.raises(ValueError, match="checksum"):
        installer.install(tmp_path, "video-downloader", "movies", confirmed_catalog="a" * 64)
    downloader.assert_called_once()
    assert not list(packages.iterdir())
