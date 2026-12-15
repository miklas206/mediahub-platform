import asyncio
import time
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from mediahub.errors import DomainError
from mediahub.update_queue import UpdateQueue


def queue_fixture(logged_in, monkeypatch):
    svc = logged_in.app.state.services
    queue = UpdateQueue(svc)
    monkeypatch.setattr(
        svc.updates,
        "summary",
        lambda: {
            "items": [
                {"id": "mediahub-core", "name": "Core", "updateAvailable": True},
                {"id": "seedbox-agent", "name": "Agent", "updateAvailable": True},
            ]
        },
    )
    monkeypatch.setattr(svc.updates, "check_all", AsyncMock())
    monkeypatch.setattr(queue, "check", AsyncMock(return_value={"updateAvailable": True}))
    return queue


def test_queue_continues_after_request_task_has_finished(logged_in, monkeypatch):
    queue = queue_fixture(logged_in, monkeypatch)

    async def scenario():
        gate = asyncio.Event()
        launched = []

        async def launch(item, checked):
            launched.append(item["kind"])
            await gate.wait()
            return {"operationId": item["kind"], "state": "running"}

        async def operation(item):
            if item["state"] == "pending":
                return {"state": "idle"}
            return {"operationId": item["kind"], "state": "succeeded", "message": "Verified"}

        monkeypatch.setattr(queue, "launch", launch)
        monkeypatch.setattr(queue, "operation", operation)
        request_id = uuid4()
        request = asyncio.create_task(queue.start(["mediahub-core", "seedbox-agent"], request_id))
        result = await request
        assert request.done() and result["state"] == "running"
        assert queue.task is not request and not queue.task.done()
        # A retry after losing the HTTP acknowledgement returns the same queue.
        assert (await queue.start(["mediahub-core"], request_id))["operationId"] == str(request_id)
        with pytest.raises(DomainError, match="already running"):
            await queue.start(["mediahub-core"], uuid4())
        gate.set()
        await queue.task
        assert launched == ["agent", "core"]
        restored = UpdateQueue(queue.svc).status()
        assert restored["state"] == "succeeded"
        assert restored["coreUpdated"]
        assert restored["progress"] == 100

    asyncio.run(scenario())


def test_resume_waits_for_same_operation_without_reinstall(logged_in, monkeypatch):
    queue = queue_fixture(logged_in, monkeypatch)
    queue.save(
        {
            "operationId": str(uuid4()),
            "state": "running",
            "logs": [],
            "coreUpdated": False,
            "items": [
                {
                    "id": "mediahub-core",
                    "name": "Core",
                    "kind": "core",
                    "state": "waiting",
                    "operationId": "existing",
                    "deadline": time.time() + 300,
                }
            ],
        }
    )
    launch = AsyncMock()
    monkeypatch.setattr(queue, "launch", launch)
    monkeypatch.setattr(
        queue,
        "operation",
        AsyncMock(return_value={"operationId": "existing", "state": "succeeded"}),
    )

    async def scenario():
        queue.resume()
        await queue.task

    asyncio.run(scenario())
    assert queue.status()["state"] == "succeeded"
    launch.assert_not_called()


@pytest.mark.parametrize("state", ["failed", "rolled_back", "interrupted"])
def test_failure_stops_queue_and_keeps_console(logged_in, monkeypatch, state):
    queue = queue_fixture(logged_in, monkeypatch)
    launch = AsyncMock(return_value={"operationId": "new"})
    monkeypatch.setattr(queue, "launch", launch)

    async def operation(item):
        return (
            {"state": "idle"}
            if item["state"] == "pending"
            else {
                "state": state,
                "operationId": "new",
                "message": "Verification failed",
                "logs": ["Build finished"],
            }
        )

    monkeypatch.setattr(queue, "operation", operation)

    async def scenario():
        await queue.start(["mediahub-core", "seedbox-agent"], uuid4())
        await queue.task

    asyncio.run(scenario())
    assert queue.status()["state"] == "failed"
    assert "Build finished" in queue.status()["logs"]
    assert queue.status()["items"][1]["state"] == "pending"
    assert launch.await_count == 1


def test_uncertain_acknowledgement_never_repeats_install(logged_in, monkeypatch):
    queue = queue_fixture(logged_in, monkeypatch)
    queue.save(
        {
            "operationId": str(uuid4()),
            "state": "running",
            "logs": [],
            "coreUpdated": False,
            "items": [
                {
                    "id": "mediahub-core",
                    "name": "Core",
                    "kind": "core",
                    "state": "starting",
                    "previousOperationId": "old",
                    "deadline": time.time() + 300,
                }
            ],
        }
    )
    monkeypatch.setattr(
        queue, "operation", AsyncMock(return_value={"operationId": "old", "state": "succeeded"})
    )
    launch = AsyncMock()
    monkeypatch.setattr(queue, "launch", launch)
    asyncio.run(queue.run(queue.status(), recovering=True))
    assert queue.status()["state"] == "failed"
    launch.assert_not_called()


def test_no_update_is_not_installed_and_unknown_selection_is_rejected(logged_in, monkeypatch):
    queue = queue_fixture(logged_in, monkeypatch)
    monkeypatch.setattr(queue, "check", AsyncMock(return_value={"updateAvailable": False}))
    launch = AsyncMock()
    monkeypatch.setattr(queue, "launch", launch)

    async def scenario():
        with pytest.raises(DomainError):
            await queue.start(["unverified-app"], uuid4())
        await queue.start(["mediahub-core"], uuid4())
        await queue.task

    asyncio.run(scenario())
    assert queue.status()["state"] == "succeeded"
    assert not queue.status()["coreUpdated"]
    launch.assert_not_called()


def test_queue_api_requires_https_and_does_not_start_on_get(logged_in, monkeypatch):
    start = AsyncMock()
    monkeypatch.setattr(logged_in.app.state.services.update_queue, "start", start)
    assert logged_in.get("/api/v1/updates/queue").json()["data"]["state"] == "idle"
    response = logged_in.post(
        "/api/v1/updates/queue", json={"requestId": str(uuid4()), "ids": ["mediahub-core"]}
    )
    assert response.status_code == 403
    start.assert_not_called()


@pytest.mark.parametrize("kind", ["mediaseed", "mediavpn"])
def test_queue_selected_first_party_app_does_not_launch_core_or_other_app(
    logged_in, monkeypatch, kind
):
    queue = queue_fixture(logged_in, monkeypatch)
    monkeypatch.setattr(
        queue.svc.updates,
        "summary",
        lambda: {"items": [{"id": kind, "name": kind, "updateAvailable": True}]},
    )
    monkeypatch.setattr(
        queue.svc.apps, "get", lambda _: {"packageId": "org.mediahub." + kind, "isMock": False}
    )
    launched = []

    async def launch(item, checked):
        launched.append(item["id"])
        return {"state": "succeeded", "operationId": "selected"}

    async def operation(item):
        return (
            {"state": "idle"}
            if item["state"] == "pending"
            else {"state": "succeeded", "operationId": "selected"}
        )

    monkeypatch.setattr(queue, "launch", launch)
    monkeypatch.setattr(queue, "operation", operation)

    async def scenario():
        await queue.start([kind], uuid4())
        await queue.task

    asyncio.run(scenario())
    assert launched == [kind]
    assert queue.status()["state"] == "succeeded"
    assert queue.status()["coreUpdated"] is False


@pytest.mark.parametrize(
    "metadata", [{"stale": True}, {"checkStatus": "deferred"}, {"checkStatus": "failed"}]
)
def test_stale_positive_selection_is_never_installed(logged_in, monkeypatch, metadata):
    queue = queue_fixture(logged_in, monkeypatch)
    monkeypatch.setattr(
        queue.svc.updates,
        "summary",
        lambda: {
            "items": [
                {"id": "mediahub-core", "name": "Core", "updateAvailable": True, **metadata},
            ]
        },
    )
    with pytest.raises(DomainError):
        asyncio.run(queue.start(["mediahub-core"], uuid4()))
    assert queue.task is None


def test_fresh_recheck_rejects_deferred_positive_before_launch(logged_in, monkeypatch):
    queue = queue_fixture(logged_in, monkeypatch)
    monkeypatch.setattr(
        queue, "check", AsyncMock(return_value={"updateAvailable": True, "checkStatus": "deferred"})
    )
    launch = AsyncMock()
    monkeypatch.setattr(queue, "launch", launch)

    async def scenario():
        await queue.start(["mediahub-core"], uuid4())
        await queue.task

    asyncio.run(scenario())
    launch.assert_not_called()
    assert queue.status()["state"] == "failed"


def test_wait_survives_restart_and_a_new_job_during_handoff(logged_in, monkeypatch):
    first = queue_fixture(logged_in, monkeypatch)
    summary = {"items": [{"id": "test", "name": "MediaSeed", "updateAvailable": True}]}
    monkeypatch.setattr(first.svc.updates, "summary", lambda: summary)
    monkeypatch.setattr(
        first.svc.apps, "get", lambda _: {"packageId": "org.mediahub.mediaseed", "isMock": False}
    )

    async def scenario():
        active = asyncio.Event()

        async def hold_initial(item, owner, action):
            active.set()
            return {"conversions": 2}, False

        first.idle_interval = 60
        first.admission.work = hold_initial
        request_id = uuid4()
        await first.start(["test"], request_id)
        await asyncio.wait_for(active.wait(), 2)
        assert first.status()["items"][0]["state"] == "waiting_idle"
        assert "2 conversions" in first.status()["message"]
        first.check.assert_not_called()
        await first.stop()
        second = UpdateQueue(first.svc)
        second.idle_interval = 0.001
        second.check = AsyncMock(return_value={"updateAvailable": True})
        holds = []

        async def work(item, owner, action):
            assert owner == request_id.hex
            if action == "hold":
                holds.append(action)
                if len(holds) == 1:
                    return {"uploads": 1}, False
                return {}, True
            return {}, False

        second.admission.work = AsyncMock(side_effect=work)
        second.operation = AsyncMock(
            side_effect=[
                {"state": "idle"},
                {"state": "idle"},
                {"operationId": "same", "state": "succeeded"},
            ]
        )
        second.launch = AsyncMock(return_value={"operationId": "same"})
        second.resume()
        original = second.task
        second.resume()
        assert second.task is original
        await asyncio.wait_for(second.task, 2)
        second.launch.assert_awaited_once()
        job = await second.start(["test"], request_id)
        assert job["state"] == "succeeded"
        assert any("1 upload" in log for log in job["logs"])
        assert "blockers" not in job["items"][0]
        assert second.admission.work.await_args.args[-1] == "release"
        second.launch.assert_awaited_once()

    asyncio.run(scenario())


def test_wait_does_not_replace_a_previously_approved_release(logged_in, monkeypatch):
    queue = queue_fixture(logged_in, monkeypatch)
    monkeypatch.setattr(
        queue.svc.updates,
        "summary",
        lambda: {
            "items": [
                {
                    "id": "test",
                    "name": "MediaVPN",
                    "latestCommit": "a" * 40,
                    "updateAvailable": True,
                }
            ]
        },
    )
    monkeypatch.setattr(
        queue.svc.apps, "get", lambda _: {"packageId": "org.mediahub.mediavpn", "isMock": False}
    )
    queue.check.return_value = {"updateAvailable": True, "latestCommit": "b" * 40}
    queue.launch = AsyncMock()

    async def scenario():
        await queue.start(["test"], uuid4())
        await queue.task
        assert queue.status()["state"] == "failed"
        assert "release changed" in queue.status()["message"]
        queue.launch.assert_not_awaited()

    asyncio.run(scenario())


def test_cancel_only_matching_unstarted_wait_does_not_resume(logged_in, monkeypatch):
    queue = queue_fixture(logged_in, monkeypatch)

    async def scenario():
        active = asyncio.Event()

        async def hold(item, owner, action):
            active.set()
            return {"unavailable": 1}, False

        queue.admission.work = hold
        queue.launch = AsyncMock()
        queue.idle_interval = 60
        request = uuid4()
        await queue.start(["mediahub-core"], request)
        with pytest.raises(DomainError):
            await queue.cancel_waiting(request)
        await asyncio.wait_for(active.wait(), 2)
        with pytest.raises(DomainError):
            await queue.cancel_waiting(uuid4())
        cancelled = await queue.cancel_waiting(request)
        assert cancelled["state"] == "cancelled"
        assert cancelled["items"][0]["state"] == "cancelled"
        assert "blockers" not in cancelled["items"][0]
        restored = UpdateQueue(queue.svc)
        restored.resume()
        assert restored.task is None
        queue.launch.assert_not_awaited()

    asyncio.run(scenario())


def test_plex_safely_requeues_playback_started_during_image_pull(logged_in, monkeypatch):
    from types import SimpleNamespace

    queue = queue_fixture(logged_in, monkeypatch)
    digest = "sha256:" + "b" * 64
    summary = {
        "items": [
            {
                "id": "plex",
                "name": "Plex",
                "updateAvailable": True,
                "latestImageDigest": digest,
                "latestVersion": "1.0",
            }
        ]
    }
    monkeypatch.setattr(queue.svc.updates, "summary", lambda: summary)
    monkeypatch.setattr(
        queue.svc.apps, "get", lambda _: {"packageId": "org.mediahub.plex", "isMock": False}
    )
    queue.check.return_value = {"latestVersion": digest, "updateAvailable": True}
    queue.idle_interval = 0.001
    pulls = []
    work = []

    async def request(method, url, body=None):
        if method == "POST":
            assert url == "/v1/plex/update"
            assert body == {"expectedDigest": digest}
            pulls.append(body)
            return {"operationId": str(len(pulls)), "state": "running"}
        assert url == "/v1/plex/status"
        if not pulls:
            operation = {"state": "idle"}
        elif len(pulls) == 1:
            operation = {
                "state": "deferred",
                "operationId": "1",
                "reason": "active_playback",
                "activeStreams": 2,
            }
        else:
            operation = {"state": "succeeded", "operationId": "2"}
        active = 1 if len(pulls) == 1 and 1 not in work else 0
        work.append(active)
        return {"operation": operation, "plex": {"activeStreams": active, "running": True}}

    client = SimpleNamespace(trusted_transport=True, request=request)
    adapter = SimpleNamespace(
        client_factory=lambda _: client,
        host_id="local",
        status=AsyncMock(side_effect=AssertionError("must bypass cached status")),
    )
    monkeypatch.setattr(queue.svc.apps, "adapter", lambda _: adapter)

    async def scenario():
        await queue.start(["plex"], uuid4())
        await asyncio.wait_for(queue.task, 3)
        result = queue.status()
        assert result["state"] == "succeeded"
        assert len(pulls) == 2
        assert any("2 active playbacks" in line for line in result["logs"])
        assert result["items"][0]["operationId"] == "2"
        assert queue.check.await_count == 2

    asyncio.run(scenario())
