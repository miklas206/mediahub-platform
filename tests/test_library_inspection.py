"""Reading a sample requires the managed server, its own uid and an approved mount."""

import asyncio
import json
import os
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from xml.etree import ElementTree

import httpx
import pytest
from mediahub.db import InstalledApp, Setting
from mediahub.errors import DomainError

from agent import library_inspection as check

CID = "a" * 64
ROOT = "/media/movies/1"


def inspect_row(path=ROOT):
    return {
        "Id": CID,
        "State": {"Running": True, "StartedAt": "a"},
        "Mounts": [{"Type": "bind", "Destination": path, "Source": "/private", "RW": False}],
        "Config": {"User": "1000:1000"},
    }


def run(root):
    return check.parse_check(
        subprocess.check_output(["/bin/sh", "-c", check.CHECK, "test", str(root)], timeout=6)
    )


@pytest.mark.skipif(os.name != "posix", reason="Linux container utility")
def test_real_probe_empty_unreadable_links_and_quoted_names(tmp_path):
    root = tmp_path / "single ' quote"
    assert run(root) == {"state": "missing"}
    root.mkdir()
    assert run(root) == {"state": "empty"}
    if os.getuid() != 0:
        root.chmod(0)
        try:
            assert run(root) == {"state": "denied"}
        finally:
            root.chmod(0o700)
    video = tmp_path / "outside.mp4"
    video.write_bytes(b"synthetic")
    (root / "disallowed.mkv").symlink_to(video)
    (root / "again").symlink_to(tmp_path)
    assert run(root) == {"state": "noSample"}
    sub = root / "2026"
    sub.mkdir()
    video.rename(sub / "Film $(false) æ & ø.MKV")
    assert run(root) == {"state": "sample", "sample": "Film $(false) æ & ø.MKV"}
    assert check.parse_check(b"sample:/private/path.mkv") == {"state": "unknown"}
    assert check.parse_check("sample:a\u202e\nb.mp4".encode())["sample"] == "ab.mp4"


@pytest.mark.parametrize(
    "exitcode,cid,output,state",
    [
        (0, CID, b"sample:Skagen.mp4", "sample"),
        (124, CID, b"empty", "unknown"),
        (0, "b" * 64, b"empty", "unknown"),
        (0, CID, b"bogus", "unknown"),
        (0, CID, b"x" * 1025, "unknown"),
    ],
)
def test_command_is_fixed_and_bound_to_server(monkeypatch, exitcode, cid, output, state):
    created = []

    def handler(request):
        path = request.url.path
        if path == f"/containers/{CID}/exec":
            spec = json.loads(request.content)
            assert spec["User"] == "1000:1000"
            assert spec["Cmd"][-3:] == [check.CHECK, "check", ROOT]
            assert not spec.get("Privileged")
            created.append(path)
            return httpx.Response(201, json={"Id": "b" * 64})
        if path.endswith("/start"):
            return httpx.Response(200, content=output)
        assert path.endswith("/json")
        return httpx.Response(
            200, json={"Running": False, "ContainerID": cid, "ExitCode": exitcode}
        )

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(handler))
    info = inspect_row()
    result = asyncio.run(
        check.folders(
            "stub", info, {ROOT: "/private"}, [{"name": "Film", "locations": [ROOT + "/test"]}]
        )
    )
    assert len(created) == 1 and result[0]["state"] == state and result[0]["libraries"] == ["Film"]
    for field, value in (
        ("Destination", "/"),
        ("Source", "/other"),
        ("Type", "volume"),
        ("RW", True),
    ):
        row = inspect_row()
        row["Mounts"][0][field] = value
        assert (
            asyncio.run(check.folders("stub", row, {ROOT: "/private"}, []))[0]["state"] == "missing"
        )
    assert len(created) == 1
    info["Config"]["User"] = "0:0"
    with pytest.raises(DomainError):
        asyncio.run(check.folders("stub", info, {ROOT: "/private"}, []))


def test_plex_stopped_restarted_storage_and_account(monkeypatch):
    cfg = SimpleNamespace(mounts=[SimpleNamespace(target=ROOT, source="/private", readOnly=True)])
    old = inspect_row()
    new = inspect_row()
    new["State"]["StartedAt"] = "b"
    control = SimpleNamespace(
        socket="socket",
        policy=lambda: cfg,
        inspect=AsyncMock(return_value=old),
        storage_verified=AsyncMock(return_value=True),
        plex_get=AsyncMock(
            side_effect=[
                ElementTree.fromstring('<MediaContainer claimed="0"/>'),
                DomainError("key", "key", 409),
            ]
        ),
    )
    runtime = SimpleNamespace(control=control, state_dir=None)
    probe = AsyncMock(return_value=[])
    monkeypatch.setattr(check, "folders", probe)

    def inspect():
        return asyncio.run(check.inspect_library("plex", runtime, None))

    info = inspect()
    assert info["state"] == "account" and info["claimed"] is False
    assert "private" not in json.dumps(info)
    probe.assert_awaited_once()
    old["State"]["Running"] = False
    assert inspect() == {"state": "stopped"}
    old["State"]["Running"] = True
    control.storage_verified.return_value = False
    assert inspect() == {"state": "storage"}
    assert check.confirmed(info, old, new, 1) == {"state": "changed"}
    runtime.checking_library = True
    with pytest.raises(DomainError) as error:
        inspect()
    assert error.value.code == "library_busy"


def test_jellyfin_last_scan_no_path_and_redacted_details():
    index = SimpleNamespace(
        query=AsyncMock(
            side_effect=[
                [
                    {
                        "Key": "RefreshLibrary",
                        "State": "Idle",
                        "LastExecutionResult": {
                            "EndTimeUtc": "2026-12-01T10:01:00Z",
                            "Status": "Completed",
                            "Error": "private",
                        },
                    }
                ],
                {
                    "Items": [
                        {
                            "Name": "Skagen",
                            "Path": "/private/a",
                            "DateCreated": "2026-12-01T10:00:00Z",
                        }
                    ]
                },
            ]
        )
    )
    info = asyncio.run(check.recent(index))
    assert info["scan"]["success"] and info["scan"]["ended"] == "2026-12-01T10:01:00+00:00"
    assert info["latest"]["name"] == "Skagen" and "private" not in json.dumps(info)
    index.query.side_effect = [ValueError(), {"Items": [], "TotalRecordCount": 0}]
    assert asyncio.run(check.recent(index)) == {"latest": None}


@pytest.mark.parametrize("provider", ["plex", "jellyfin"])
def test_inspection_is_bound_to_host_and_admin_session(logged_in, monkeypatch, provider):
    svc = logged_in.app.state.services
    monkeypatch.setattr(svc.setup, "require_complete", Mock())
    path = "/api/v1/library/inspection/" + provider
    url = "https://127.0.0.1:18765" + path
    assert logged_in.post(path).status_code == 403
    assert logged_in.post(url).status_code == 409
    with svc.sessions.begin() as db:
        db.add(
            InstalledApp(
                package_id="org.mediahub." + provider,
                name=provider,
                version="1",
                state="running",
                is_mock=False,
            )
        )
        db.add(
            Setting(
                key="plex_installation"
                if provider == "plex"
                else "container_installation_jellyfin",
                value={"hostId": "local", "installationId": "a"},
            )
        )
    agent = SimpleNamespace(
        trusted_transport=True, request=AsyncMock(return_value={"state": "ready"})
    )
    monkeypatch.setattr(svc.hosts, "client", lambda host: agent)
    response = logged_in.post(url, json={"path": "/", "user": "root"})
    assert response.json()["data"]["state"] == "ready"
    agent.request.assert_awaited_once_with("POST", "/v1/library/inspection/" + provider)
    assert (
        logged_in.post("https://127.0.0.1:18765/api/v1/library/inspection/bad").status_code == 422
    )
    logged_in.headers.pop("X-MediaHub-CSRF")
    assert logged_in.post(url).status_code == 403
