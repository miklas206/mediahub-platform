import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from mediahub.db import ExternalIntegration
from mediahub.errors import DomainError
from mediahub.integrations.api import IntegrationInput
from mediahub.integrations.fjordhub import FjordHubClient
from mediahub.integrations.provider import IntegrationSnapshot
from test_integrations_api import body

PREFIX = "/api/v1/integrations/"
CONNECT = PREFIX + "fjordhub/connect"
ONLINE = IntegrationSnapshot(
    status="online",
    revision="5c69330563d8",
    capabilities=["docker.resources.read"],
    apps=[{"id": "fjordseed", "container_count": 1, "running_count": 1}],
)


def test_confirm_pairing_before_save_and_preserve_known_working_token(logged_in):
    svc = logged_in.app.state.services
    sync = AsyncMock(
        side_effect=[
            ONLINE,
            IntegrationSnapshot(status="authentication_failed"),
            IntegrationSnapshot(status="timeout"),
        ]
    )
    svc.integrations.provider_factory = lambda *a, **kw: SimpleNamespace(sync=sync)
    saved = logged_in.post(CONNECT, json=body())
    assert saved.status_code == 200
    data = saved.json()["data"]
    assert data["lastSuccessfulSync"] and data["snapshot"]["revision"] == ONLINE.revision
    assert len(data["snapshot"]["apps"]) == 1
    assert body()["accessToken"] not in saved.text
    for status in (422, 409):
        response = logged_in.post(
            CONNECT, json={**body(), "accessToken": "invalid-test-token-for-rotation"}
        )
        assert response.status_code == status and "invalid-test-token" not in response.text
        assert logged_in.get(PREFIX.rstrip("/")).json()["data"] == [data]
    with svc.sessions() as db:
        row = db.get(ExternalIntegration, data["id"])
        assert svc.integrations.store.get(row.secret_reference).decode() == body()["accessToken"]


def test_reconnect_expired_offline_snapshot_respects_provider_delay_and_does_not_duplicate(
    logged_in,
):
    svc = logged_in.app.state.services
    sync = AsyncMock(side_effect=[ONLINE, IntegrationSnapshot(status="timeout"), ONLINE])
    svc.integrations.provider_factory = lambda *a, **kw: SimpleNamespace(sync=sync)
    identifier = logged_in.post(CONNECT, json=body()).json()["data"]["id"]
    with svc.sessions.begin() as db:
        row = db.get(ExternalIntegration, identifier)
        row.next_sync = 0
        reference = row.secret_reference
    last = logged_in.post(PREFIX + identifier + "/refresh", json={}).json()["data"]
    assert last["snapshot"]["stale"] and last["snapshot"]["apps"] == ONLINE.apps
    assert last["snapshot"]["checked_at"]
    url = PREFIX + identifier + "/reconnect"
    assert logged_in.post(url, json={}).json()["data"] == last
    for status, delay in [
        ("rate_limited", 360),
        ("offline", 530),
        ("authentication_failed", None),
        ("timeout", None),
    ]:
        with svc.sessions.begin() as db:
            row = db.get(ExternalIntegration, identifier)
            row.next_sync = int(time.time()) + 600
            row.snapshot = {
                **row.snapshot,
                "checked_at": int(time.time()) - 11,
                "status": status,
                "retry_after": delay,
            }
        response = logged_in.post(url, json={}).json()["data"]["snapshot"]
        if status != "timeout":
            assert response["status"] == status and sync.await_count == 2
        else:
            assert (
                response["status"] == "online" and not response["stale"] and sync.await_count == 3
            )
            assert response["apps"] == ONLINE.apps
    assert len(svc.integrations.list()) == 1
    with svc.sessions() as db:
        assert db.get(ExternalIntegration, identifier).secret_reference == reference
    svc.integrations.disconnect(identifier)
    assert logged_in.post(url, json={}).status_code == 409


def test_repairing_cannot_undo_an_intervening_disconnect(logged_in):
    service = logged_in.app.state.services.integrations
    inputs = IntegrationInput(**body())
    saved = service.save(inputs)

    async def interrupt():
        service.disconnect(saved["id"])
        return ONLINE

    service.provider_factory = lambda *a, **kw: SimpleNamespace(sync=interrupt)
    with pytest.raises(DomainError, match="Connection changed"):
        asyncio.run(service.connect(inputs))
    assert service.list()[0]["enabled"] is False
    assert not service.list()[0]["tokenConfigured"]


def test_five_app_inventory_read_deadline_and_verified_revision():
    def handle(request):
        assert request.extensions["timeout"] == {"connect": 5, "read": 15, "pool": 5, "write": 5}
        assert request.url.path == "/api/integrations/v1/resources"
        return httpx.Response(
            200,
            json={
                "ok": True,
                "capacity": {},
                "hub": {},
                "apps": ONLINE.apps,
                "app_info": {},
                "updates": {
                    "fjordhub": {
                        "ok": True,
                        "app_id": "fjordhub",
                        "running": False,
                        "update_available": False,
                        "current_rev": "5c69330563d8aa00",
                    }
                },
            },
        )

    client = FjordHubClient(
        body()["baseUrl"], body()["accessToken"], transport=httpx.MockTransport(handle)
    )
    snapshot = asyncio.run(client.sync())
    assert snapshot.status == "online" and snapshot.revision == ONLINE.revision
    assert snapshot.version is None
