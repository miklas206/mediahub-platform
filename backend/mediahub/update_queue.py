"""Persistent update queue owned by Core, never by a browser connection."""

import asyncio
import time
from uuid import UUID

from sqlalchemy import select

from mediahub.db import Setting
from mediahub.errors import DomainError
from mediahub.fjordhub_deploy import clean_line
from mediahub.update_admission import UpdateAdmission, waiting_message

KEY = "updates.queue"
ACTIVE = {"running", "downloading", "staged", "building", "installing", "verifying", "rolling_back"}
FAILED = {"failed", "rolled_back", "interrupted", "invalid", "unavailable", "idle"}


class UpdateQueue:
    def __init__(self, svc):
        self.svc = svc
        self.admission = UpdateAdmission(svc)
        self.idle_interval = 5
        self.waiting_id = None
        self.task = None
        self.lock = asyncio.Lock()

    def status(self):
        with self.svc.sessions() as db:
            row = db.scalar(select(Setting).where(Setting.key == KEY))
            return dict(row.value) if row else {"state": "idle", "items": [], "logs": []}

    def save(self, job, message=None):
        if message:
            job["message"] = clean_line(message, "")
            if not job["logs"] or job["logs"][-1] != job["message"]:
                job["logs"] = (job["logs"] + [job["message"]])[-200:]
        with self.svc.sessions.begin() as db:
            row = db.scalar(select(Setting).where(Setting.key == KEY))
            if row:
                row.value = dict(job)
            else:
                db.add(Setting(key=KEY, value=dict(job)))

    async def start(self, identifiers, request_id):
        request_id = str(UUID(str(request_id)))
        async with self.lock:
            previous = self.status()
            if previous.get("operationId") == request_id:
                return previous
            if previous["state"] == "running" or (self.task and not self.task.done()):
                raise DomainError("update_queue_busy", "An update queue is already running", 409)
            available = {
                item["id"]: item
                for item in self.svc.updates.summary()["items"]
                if item.get("updateAvailable") is True
                and item.get("checkStatus", "checked") == "checked"
                and not item.get("stale")
            }
            items = []
            for identifier in dict.fromkeys(identifiers):
                item = available.get(identifier)
                if not item:
                    raise DomainError("update_not_available", "Check available updates again", 409)
                kind = {"mediahub-core": "core", "seedbox-agent": "agent"}.get(identifier)
                if kind is None:
                    app = self.svc.apps.get(identifier)
                    if app["isMock"] or app["packageId"] not in {
                        "org.mediahub.plex",
                        "org.mediahub.mediaseed",
                        "org.mediahub.mediavpn",
                    }:
                        raise DomainError(
                            "manual_update_required", "This app requires a manual update", 409
                        )
                    kind = "managed" if app["packageId"] != "org.mediahub.plex" else "plex"
                entry = {"id": identifier, "name": item["name"], "kind": kind, "state": "pending"}
                if kind == "plex":
                    entry["approvedVersion"] = item.get("latestImageDigest")
                if kind == "managed":
                    entry["package"] = app["packageId"]
                    entry["approvedCommit"] = item.get("latestCommit")
                    entry["approvedVersion"] = item.get("latestVersion")
                items.append(entry)
            if not items:
                raise DomainError("update_not_available", "No automatic updates are available", 409)
            items.sort(key=lambda item: item["kind"] == "core")
            job = {
                "operationId": request_id,
                "state": "running",
                "items": items,
                "logs": [],
                "progress": 0,
                "coreUpdated": False,
            }
            self.save(job, "Updates continue on the server. You can leave or close this page.")
            self.task = asyncio.create_task(self.run(job))
            return job

    def resume(self):
        job = self.status()
        if job["state"] == "running" and (not self.task or self.task.done()):
            self.task = asyncio.create_task(self.run(job, recovering=True))

    async def stop(self):
        if self.task and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass

    async def cancel_waiting(self, request_id):
        # Only the advisory wait is cancellable. Never interrupt a hold,
        # installation or its verification, even with a stale browser tab.
        async with self.lock:
            job = self.status()
            if (
                job["state"] != "running"
                or job.get("operationId") != str(request_id)
                or self.waiting_id != str(request_id)
            ):
                raise DomainError("update_already_started", "The queue is no longer waiting", 409)
            await self.stop()
            job["state"] = "cancelled"
            for item in job["items"]:
                if item["state"] != "complete":
                    item["state"] = "cancelled"
                    item.pop("blockers", None)
                    item.pop("waitingSince", None)
            self.save(job, "Waiting cancelled. Remaining updates were not started.")
            return job

    async def check(self, item):
        if item["kind"] == "agent":
            result = await self.svc.agent_updates.check()
            if result.get("updateAvailable") and not result.get("installReady"):
                raise DomainError(
                    "agent_ssh_required", "Prepare SSH access for the Seedbox Agent first", 409
                )
            return result
        if item["kind"] == "core":
            return await self.svc.updates.check_platform()
        return await self.svc.apps.adapter(item["id"]).updateCheck()

    async def operation(self, item):
        if item["kind"] == "managed":
            return await self.svc.apps.adapter(item["id"]).update_operation()
        if item["kind"] == "agent":
            return self.svc.agent_updates.operation()
        if item["kind"] == "core":
            return self.svc.platform_update.status()
        adapter = self.svc.apps.adapter(item["id"])
        client = adapter.client_factory(adapter.host_id)
        if not client.trusted_transport:
            raise DomainError("agent_tls_required", "Plex requires a trusted HTTPS Agent", 409)
        # A cached pre-launch "idle" response must never end the transaction.
        report = await client.request("GET", "/v1/plex/status")
        return report.get("operation") or {"state": "idle"}

    async def launch(self, item, checked):
        if item["kind"] == "agent":
            return await self.svc.agent_updates.start()
        if item["kind"] == "core":
            return await self.svc.platform_update.install(checked)
        adapter = self.svc.apps.adapter(item["id"])
        if item["kind"] == "managed":
            return await adapter.update(checked)
        client = adapter.client_factory(adapter.host_id)
        if not client.trusted_transport:
            raise DomainError("agent_tls_required", "Plex requires a trusted HTTPS Agent", 409)
        if item.get("approvedVersion"):
            return await client.request(
                "POST", "/v1/plex/update", {"expectedDigest": item["approvedVersion"]}
            )
        return await client.request("POST", "/v1/plex/update")

    async def wait_for_idle(self, job, item, owner):
        while True:
            blockers, _ = await self.admission.work(item, owner, "check")
            if not blockers:
                self.waiting_id = None
                item.pop("blockers", None)
                item.pop("waitingSince", None)
                item["state"] = "pending"
                return
            self.waiting(job, item, blockers)
            await asyncio.sleep(self.idle_interval)

    def waiting(self, job, item, blockers):
        self.waiting_id = job["operationId"]
        if item.get("blockers") == blockers and item["state"] == "waiting_idle":
            return
        item.setdefault("waitingSince", int(time.time()))
        item.update(state="waiting_idle", blockers=blockers)
        self.save(job, waiting_message(item, blockers))

    async def release(self, job, item):
        if item.get("held"):
            await self.admission.work(item, UUID(job["operationId"]).hex, "release")
            item.pop("held", None)

    async def run(self, job, recovering=False):
        item = None
        try:
            index = 0
            while index < len(job["items"]):
                item = job["items"][index]
                if item["state"] == "complete":
                    index += 1
                    continue
                if recovering and item["state"] in {"starting", "waiting"}:
                    # Never repeat an install whose acknowledgement may have been lost.
                    current = await self.operation(item)
                    actual = current.get("operationId")
                    expected = item.get("operationId")
                    if (
                        not actual
                        or (expected and actual != expected)
                        or (not expected and actual == item.get("previousOperationId"))
                    ):
                        raise DomainError(
                            "update_uncertain",
                            "Core restarted during an update; inspect the component before retrying",
                            409,
                        )
                    item.update(state="waiting", operationId=actual)
                    self.save(job, "Reconnected to the existing server update")
                while item["state"] in {"pending", "waiting_idle"}:
                    owner = UUID(job["operationId"]).hex
                    await self.wait_for_idle(job, item, owner)
                    checked = await self.check(item)
                    available = checked.get("updateAvailable") is True
                    if (
                        checked.get("supported") is False
                        or checked.get("checkStatus", "checked") != "checked"
                        or checked.get("stale")
                    ):
                        raise DomainError(
                            "update_unverified", "This update could not be verified", 409
                        )
                    if not available:
                        item["state"] = "complete"
                        self.save(job, item["name"] + ": already up to date; skipped")
                        break
                    if any(
                        item.get(old) and item[old] != checked.get(new)
                        for old, new in (
                            ("approvedCommit", "latestCommit"),
                            ("approvedVersion", "latestVersion"),
                        )
                    ):
                        raise DomainError(
                            "update_changed",
                            "The selected release changed while waiting. Review it again",
                            409,
                        )
                    current = await self.operation(item)
                    if current.get("state") in ACTIVE:
                        raise DomainError(
                            "update_busy", "A component update is already running", 409
                        )
                    # A new job can arrive while the release is being checked.
                    blockers, held = await self.admission.work(item, owner, "hold")
                    if blockers:
                        self.waiting(job, item, blockers)
                        await asyncio.sleep(self.idle_interval)
                        continue
                    if held:
                        item["held"] = True
                    item.update(
                        state="starting",
                        previousOperationId=current.get("operationId"),
                        deadline=time.time() + (13500 if item["kind"] == "core" else 4500),
                    )
                    self.save(job, item["name"] + ": starting update")
                    started = await self.launch(item, checked)
                    item.update(state="waiting", operationId=started.get("operationId"))
                    self.save(job)
                if item["state"] == "complete":
                    continue
                renew_at = 0 if recovering else time.monotonic() + 20
                while True:
                    if item.get("held") and time.monotonic() >= renew_at:
                        await self.admission.work(item, UUID(job["operationId"]).hex, "hold")
                        renew_at = time.monotonic() + 20
                    if time.time() >= item["deadline"]:
                        raise DomainError(
                            "update_timeout", "Timed out waiting for verified completion", 409
                        )
                    try:
                        current = await self.operation(item)
                    except DomainError:
                        self.save(
                            job,
                            item["name"]
                            + ": reconnecting; the install request will not be repeated",
                        )
                        await asyncio.sleep(2)
                        continue
                    if (
                        item.get("operationId")
                        and current.get("operationId") != item["operationId"]
                    ):
                        raise DomainError(
                            "update_changed", "The component operation changed; queue stopped", 409
                        )
                    state = current.get("state")
                    if item["kind"] == "plex" and state == "deferred":
                        count = current.get("activeStreams")
                        if (
                            current.get("reason") != "active_playback"
                            or type(count) is not int
                            or count < 1
                        ):
                            raise DomainError(
                                "update_unverified", "Playback could not be verified", 409
                            )
                        item.pop("operationId", None)
                        item.pop("deadline", None)
                        self.waiting(job, item, {"playbacks": count})
                        await asyncio.sleep(self.idle_interval)
                        break
                    progress = current.get(
                        "progress",
                        {"building": 20, "installing": 75, "verifying": 90, "succeeded": 100}.get(
                            state, 10
                        ),
                    )
                    if type(progress) not in {float, int}:
                        progress = 10
                    job["progress"] = round(
                        (index + max(0, min(100, progress)) / 100) / len(job["items"]) * 100
                    )
                    for line in current.get("logs") or []:
                        safe = clean_line(str(line), "")
                        if safe and safe not in job["logs"]:
                            job["logs"] = (job["logs"] + [safe])[-200:]
                    self.save(job, item["name"] + ": " + (current.get("message") or "Updating"))
                    if state == "succeeded":
                        await self.release(job, item)
                        item["state"] = "complete"
                        job["coreUpdated"] |= item["kind"] == "core"
                        self.save(job)
                        break
                    if state in FAILED:
                        await self.release(job, item)
                        raise DomainError(
                            "update_failed", current.get("message", "Update failed"), 409
                        )
                    await asyncio.sleep(2)
            job.update(state="succeeded", progress=100)
            self.save(job, "All queued updates completed. Any manual updates remain separate.")
        except Exception as error:
            if item:
                if item["state"] == "starting" and isinstance(error, DomainError):
                    await self.release(job, item)
                item["state"] = "error"
            job["state"] = "failed"
            reason = (
                str(error)
                if isinstance(error, DomainError)
                else "Inspect the component status and log before retrying"
            )
            self.save(
                job, "Update queue stopped: " + reason + ". Remaining updates were not started."
            )
        finally:
            self.waiting_id = None
            if job["state"] != "running":
                try:
                    await self.svc.updates.check_all()
                    job["summaryUpdated"] = True
                    self.save(job)
                except Exception:
                    pass
