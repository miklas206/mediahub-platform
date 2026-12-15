import asyncio
import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from mediahub.update_admission import SEED, UpdateAdmission


def fixture(tmp_path):
    token = tmp_path / "integration.key"
    token.write_bytes(b"synthetic-only" * 4)
    app = {
        "State": {"Running": True},
        "Config": {
            "Labels": {"org.mediahub.app.version": "0.1.50", "com.docker.compose.service": "app"}
        },
    }
    manager = SimpleNamespace(
        policy={SEED: SimpleNamespace(integrationTokenFile=token)},
        containers=AsyncMock(return_value=[app]),
    )
    svc = SimpleNamespace(
        managed_apps=manager,
        shared_vpn=SimpleNamespace(seed_installed=lambda: True),
        config=SimpleNamespace(sso_app_urls={SEED: "https://seed.invalid"}, agent_ca_file=None),
    )
    return UpdateAdmission(svc), app, token


@pytest.mark.parametrize(
    "reply,expected",
    [
        ({"held": False, "blockers": {"conversions": 2}}, ({"conversions": 2}, False)),
        ({"held": True, "blockers": {}}, ({}, True)),
        ({"held": False, "blockers": {}}, ({"unavailable": 1}, False)),
        ({"held": False, "blockers": {"private-filename": 1}}, ({"unavailable": 1}, False)),
        ({"held": False, "blockers": {"downloads": True}}, ({"unavailable": 1}, False)),
        (None, ({"unavailable": 1}, False)),
    ],
)
def test_internal_count_rejects_bad_data_and_unverified_lease(
    tmp_path, monkeypatch, reply, expected
):
    gate, _, token = fixture(tmp_path)
    owner = "a" * 32
    client = httpx.AsyncClient

    def answer(request):
        assert str(request.url) == "https://seed.invalid/api/hub/maintenance"
        body = json.loads(request.content)
        assert body["app"] == "mediavpn"
        msg = f"mediahub-maintenance-v1:mediavpn:hold:{owner}:{body['at']}".encode()
        assert (
            request.headers["X-MediaHub-Job"]
            == hmac.new(token.read_bytes(), msg, hashlib.sha256).hexdigest()
        )
        assert token.read_bytes() not in request.content
        if reply is None:
            return httpx.Response(503)
        return httpx.Response(200, json=reply)

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(answer), **kw)
    )
    item = {"kind": "managed", "package": "org.mediahub.mediavpn"}
    assert asyncio.run(gate.work(item, owner, "hold")) == expected


def test_pre_gate_and_stopped_seed_keep_the_existing_host_preflight(tmp_path):
    gate, app, _ = fixture(tmp_path)
    item = {"kind": "managed", "package": SEED}
    app["State"]["Running"] = False
    assert asyncio.run(gate.work(item, "a" * 32, "check")) == ({}, False)
    app["State"]["Running"] = True
    app["Config"]["Labels"]["org.mediahub.app.version"] = "0.1.49"
    assert asyncio.run(gate.work(item, "a" * 32, "hold")) == ({}, False)


def test_playback_monitored_via_fresh_agent_report():
    client = SimpleNamespace(
        trusted_transport=True,
        request=AsyncMock(
            side_effect=[
                {"plex": {"running": True, "activeStreams": 2}},
                {"plex": {"running": True, "activeStreams": None}},
                {"plex": {"running": True, "activeStreams": 0}},
            ]
        ),
    )
    adapter = SimpleNamespace(client_factory=lambda host: client, host_id="local")
    gate = UpdateAdmission(SimpleNamespace(apps=SimpleNamespace(adapter=lambda app: adapter)))
    item = {"kind": "plex", "id": "plex"}
    for count in ({"playbacks": 2}, {"unavailable": 1}, {}):
        assert asyncio.run(gate.work(item, "a" * 32, "check")) == (count, False)
