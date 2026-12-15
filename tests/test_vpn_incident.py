import asyncio
import json
import time
from unittest.mock import AsyncMock

from mediahub.errors import DomainError
from mediahub.vpn_incident import EVENT, TorrentConnectionMonitor


def verified(**changes):
    return {
        "enabled": True,
        "profileId": "sensitive-profile",
        "checkedAt": time.time(),
        "publicIp": "address-private",
        "vpn": "verified",
        "downloadsEnabled": True,
        "ready": True,
        **changes,
    }


def history(client):
    return [e for e in client.get("/api/v1/events/history").json()["data"] if e["event"] == EVENT]


def test_five_faults_across_restart_produce_one_entry_and_one_resolution(logged_in):
    svc = logged_in.app.state.services
    monitor = svc.torrent_connection
    monitor.observe(None)
    monitor.observe({"enabled": False})
    monitor.observe(verified())
    assert history(logged_in) == []
    for _ in range(5):
        monitor.observe(verified(downloadsEnabled=False))
    notes = [n for n in svc.events.notifications() if n["event"] == EVENT]
    assert len(notes) == 1
    [blocked] = history(logged_in)
    assert blocked["incident"]["state"] == "blocked"
    assert blocked["incident"]["resolvedAt"] is None
    monitor = TorrentConnectionMonitor(svc)
    for sample in [
        None,
        {},
        verified(checkedAt=time.time() - 120),
        verified(vpn="unverified"),
        verified(ready=False),
    ]:
        monitor.observe(sample)
    assert history(logged_in) == [blocked]
    monitor.observe(verified())
    monitor.observe(verified())
    [done] = history(logged_in)
    assert done["id"] == blocked["id"]
    assert done["incident"]["startedAt"] == blocked["timestamp"] <= done["incident"]["resolvedAt"]
    assert done["incident"]["state"] == "recovered"
    assert done["incident"]["apps"] == ["MediaVPN", "MediaSeed", "qBittorrent"]
    assert "private" not in json.dumps(done) and "sensitive" not in json.dumps(done)
    assert [n for n in svc.events.notifications() if n["event"] == EVENT] == []
    assert [n["id"] for n in svc.events.notifications(False) if n["event"] == EVENT] == [
        notes[0]["id"]
    ]


def test_unreachable_provider_then_deliberate_disconnect_is_not_recovery(logged_in, monkeypatch):
    svc = logged_in.app.state.services
    monitor = svc.torrent_connection
    monkeypatch.setattr(svc.shared_vpn, "seed_installed", lambda: True)
    vpn = AsyncMock(
        side_effect=[verified(), DomainError("unavailable", "private", 503), {"enabled": False}]
    )
    monkeypatch.setattr(svc.shared_vpn, "vpn", vpn)
    asyncio.run(monitor.check())
    asyncio.run(monitor.check())
    [event] = history(logged_in)
    assert event["incident"]["state"] == "blocked" and "private" not in event["message"]
    asyncio.run(monitor.check())
    monitor.observe(None)
    [done] = history(logged_in)
    assert done["incident"]["state"] == "disabled"
    monitor.observe(verified(ready=False))
    assert len(history(logged_in)) == 2
