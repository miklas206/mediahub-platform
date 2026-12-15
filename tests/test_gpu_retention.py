import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mediahub.apps.plex_gpu_cleanup import AdapterVersions
from mediahub.errors import DomainError
from pydantic import ValidationError

from agent.plex_gpu import NAME, PACKAGE
from agent.plex_gpu_retention import manage


def mock_machine():
    rows = {}
    for number in range(1, 5):
        identifier = str(number) * 64
        path = f"/opt/mediahub/plex-gpu-transcoder/releases/0.4.{number}-aabbccddeeff1234/runtime"
        current = number == 4
        rows[identifier] = {
            "Id": identifier,
            "Name": "/" + NAME + ("" if current else f"-previous-179310010{number}"),
            "Mounts": [
                {"Destination": "/opt/plex-gpu", "Type": "bind", "Source": path, "RW": False}
            ],
            "SizeRw": number * 1024,
            "HostConfig": {"ReadonlyRootfs": True, "Privileged": False},
            "Config": {
                "Labels": {
                    "org.mediahub.package": PACKAGE,
                    "org.mediahub.plex.installation": "ours",
                }
            },
            "State": {
                "Running": current,
                "Status": "running" if current else "exited",
                "Health": {"Status": "healthy"},
            },
        }
    removed = []

    async def docker(method, path):
        if path.startswith("/containers/json?"):
            return [{"Id": k, "Names": [v["Name"]]} for k, v in rows.items() if k != "4" * 64]
        if method == "DELETE":
            assert path.endswith("?force=0&v=0")
            identifier = path.split("/")[-1].split("?")[0]
            removed.append(identifier)
            del rows[identifier]
            return {}
        return rows[path.split("/")[2]]

    gpu = SimpleNamespace(
        registration=lambda: {"plexInstallationId": "ours"},
        owned=AsyncMock(return_value=(rows["4" * 64], "url")),
        lock=asyncio.Lock(),
        runtime=SimpleNamespace(control=SimpleNamespace(docker=docker)),
    )
    return rows, removed, lambda **kw: asyncio.run(manage(gpu, AdapterVersions(**kw)))


def test_preview_then_explicit_confirmation_protects_latest_rollback():
    rows, removed, operation = mock_machine()
    preview = operation()
    assert preview["rollback"] == "0.4.3" and preview["count"] == 2
    assert preview["bytes"] == 3072 and not removed
    with pytest.raises(DomainError):
        operation(revision=preview["revision"])
    with pytest.raises(ValidationError):
        operation(identifier="2" * 64, confirm=True)
    assert not removed
    result = operation(revision=preview["revision"], confirm=True)
    assert result["removed"] == 2 and set(rows) == {"3" * 64, "4" * 64}
    with pytest.raises(DomainError):
        operation(revision=preview["revision"], confirm=True)
    assert not operation()["count"]


@pytest.mark.parametrize("change", ["version", "owner", "running", "size", "writable", "current"])
def test_stale_preview_and_unowned_container_are_refused(change):
    rows, removed, operation = mock_machine()
    before = operation()
    entry = rows["2" * 64]
    if change == "version":
        entry["Mounts"][0]["Source"] = "/other/foreign"
    elif change == "owner":
        entry["Config"]["Labels"]["org.mediahub.plex.installation"] = "different"
    elif change == "running":
        entry["State"]["Running"] = True
    elif change == "size":
        entry["SizeRw"] += 1
    elif change == "current":
        rows["4" * 64]["State"]["Running"] = False
    else:
        entry["HostConfig"]["ReadonlyRootfs"] = False
    with pytest.raises(DomainError):
        operation(revision=before["revision"], confirm=True)
    assert not removed


def test_unrecognised_predecessor_cannot_be_substituted():
    rows, removed, operation = mock_machine()
    rows["3" * 64]["Mounts"][0]["RW"] = True
    assert operation()["count"] == 0 and operation()["rollback"] is None
    assert not removed
