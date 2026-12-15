"""Jellyfin app-data copy with a separate, stopped-container handover."""

import asyncio
import copy
import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path

from mediahub.errors import DomainError

from agent.install_files import read_json, save_json
from agent.nas_storage import app_storage_guard
from agent.storage_tree import RESERVE, capacity, measure, reject, room, target_status

TRIAL = "org.mediahub.storage.handover"
APP = "jellyfin"
NAME = "mediahub-jellyfin"
RUNNING = {"checking", "copying", "verifying", "activating", "recovering"}
PUBLIC = {
    "operationId",
    "phase",
    "storageId",
    "folder",
    "source",
    "destination",
    "bytes",
    "files",
    "directories",
    "sha256",
    "copySha256",
    "freeBytes",
    "requiredBytes",
    "processedBytes",
    "processedFiles",
    "updatedAt",
    "message",
    "partial",
}


def folder_name(app, storage_id, record):
    name = "mediahub-" + app
    if (
        app == APP
        and record
        and record.get("appDataFolder")
        and record["installation"]["storageIds"]["appdata"] == storage_id
    ):
        suffix = record["appDataFolder"]
        if not isinstance(suffix, str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}", suffix
        ):
            reject("The recorded app folder is invalid.")
        name += "-" + suffix
    return name


def _digest(record):
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()


def _paused(row):
    state = row["State"]
    return state.get("Status") in ("exited", "created") and not any(
        state.get(k) for k in ("Running", "Restarting", "Paused", "Dead")
    )


def _protected(policy, key):
    location = policy.storage.get(key)
    if not location or location.kind != "appdata":
        reject("Choose approved app data storage.")
    path = Path(location.path)
    allowed = (*policy.requiredMounts, *policy.requiredFilesystemUuids)
    if (
        path.resolve() != path
        or not path.is_dir()
        or not any(path == Path(root) or Path(root) in path.parents for root in allowed)
        or not os.access(path, os.W_OK | os.X_OK)
    ):
        reject("Reconnect the approved app storage and verify write access.")
    return path


class AppDataCopy:
    def __init__(self, apps):
        self.apps = apps
        self.path = apps.state_dir / "jellyfin-storage-copy.json"
        self.journal = apps.state_dir / "jellyfin-storage-handover.json"
        self.cancel = threading.Event()
        self.task = None
        self.job = None

    def pending(self):
        return self.journal.exists() or self.journal.is_symlink()

    def load(self):
        if self.job is None:
            self.job = read_json(self.path) if self.path.is_file() else {}
            if self.pending():
                self.job.update(
                    phase="recovery", operationId=read_json(self.journal)["operationId"]
                )
            elif self.job.get("phase") in RUNNING:
                self.job.update(
                    phase="interrupted",
                    message="The operation was interrupted. Check the original before retrying.",
                )
        return self.job

    def change(self, **changes):
        self.job.update(updatedAt=int(time.time()), **changes)
        save_json(self.path, self.job)

    def report(self):
        return {key: value for key, value in self.load().items() if key in PUBLIC}

    def progress(self, size, files):
        self.job.update(processedBytes=size, processedFiles=files)

    async def inspect(self, key):
        if not re.fullmatch(
            r"mediahub-jellyfin(?:-(?:original|trial)-[0-9a-f]{32})?|[0-9a-f]{64}", key
        ):
            reject()
        return await self.apps.request("GET", f"/containers/{key}/json", missing=True)

    def paths(self, record, policy):
        key = record["installation"]["storageIds"]["appdata"]
        source = _protected(policy, key) / folder_name(APP, key, record)
        destination = _protected(policy, self.job["storageId"]) / (NAME + "-" + self.job["folder"])
        if source == destination or source in destination.parents or destination in source.parents:
            reject("The source and destination must be separate folders.")
        return source, destination

    async def status(self):
        result = {"job": self.report(), "locations": [], "installed": False}
        if self.pending():
            return {**result, "installed": True}
        record = self.apps.record(APP)
        if not record or record.get("configurationReset"):
            return result
        policy = self.apps.policy()
        key = record["installation"]["storageIds"]["appdata"]
        result.update(
            installed=True,
            source=str(Path(policy.storage[key].path) / folder_name(APP, key, record)),
            locations=[
                {"id": k, "path": x.path, "label": x.label}
                for k, x in policy.storage.items()
                if x.kind == "appdata" and re.fullmatch(r"[a-zA-Z0-9._:-]{1,80}", k)
            ],
        )
        if self.pending() or self.load().get("phase") in RUNNING:
            return result
        row = await self.inspect(NAME)
        if row:
            self.apps.verify(row, record)
        result.update(
            stopped=bool(row and _paused(row)),
            desiredRunning=record.get("desiredRunning") is not False,
            mounted=await self.apps.storage_control.storage_verified(policy),
        )
        return result

    async def guard(self):
        record = self.apps.record(APP)
        if (
            not record
            or record.get("name") != NAME
            or record.get("resetRequired")
            or record.get("configurationReset")
        ):
            reject("Install Jellyfin in MediaHub before copying its data.")
        if self.pending():
            reject("Resolve the interrupted handover first.")
        policy = self.apps.policy()
        if record["installation"].get(
            "hostId"
        ) != policy.hostId or not await self.apps.storage_control.storage_verified(policy):
            reject("Approved storage is not verified mounted")
        source, destination = self.paths(record, policy)
        row = await self.inspect(NAME)
        if not row or not re.fullmatch(r"[a-f0-9]{64}", row.get("Id", "")):
            reject("The installed Jellyfin container is missing.")
        self.apps.verify(row, record)
        if not _paused(row) or record.get("desiredRunning") is not False:
            reject("Stop Jellyfin in MediaHub before copying its data.")
        recipe = record["container"]
        host = recipe["HostConfig"]
        if (
            recipe["Labels"].get("org.mediahub.installation") != NAME
            or recipe["Labels"].get("org.mediahub.package") != "org.mediahub.jellyfin"
            or recipe.get("User") != f"{policy.uid}:{policy.gid}"
            or host.get("NetworkMode") != "mediahub-apps"
            or host.get("RestartPolicy", {}).get("Name") != "no"
            or host.get("Binds")
            or host.get("Privileged")
        ):
            reject("This installation requires the standard managed Jellyfin network and storage.")
        writes = {m["Target"]: Path(m["Source"]) for m in host["Mounts"] if not m["ReadOnly"]}
        if (
            writes != {"/config": source, "/cache": source / "cache"}
            or not (source / "cache").is_dir()
            or (source / "cache").resolve() != source / "cache"
        ):
            reject("The app data and cache mounts do not match the installation.")
        for item in host["Mounts"]:
            path = Path(item["Source"])
            if item["ReadOnly"] and any(
                path == d or path in d.parents or d in path.parents for d in (source, destination)
            ):
                reject("App data must be separate from media folders.")
        for container in await self.apps.request("GET", "/containers/json?all=1"):
            if container["Id"] == row["Id"]:
                continue
            labels = container.get("Labels") or {}
            controller = labels.get("org.mediahub.storage") == "smb" or (
                labels.get("com.docker.compose.service") in {"agent", "core"}
                and labels.get("com.docker.compose.project") == "mediahub-platform"
            )
            for mount in container.get("Mounts", []):
                path = Path(mount.get("Source", ""))
                if mount.get("Type") == "bind" and any(
                    path == d
                    or d in path.parents
                    or (not controller and mount.get("RW", True) and path in d.parents)
                    for d in (source, destination)
                ):
                    reject("Another container is using one of these folders.")
        context = _digest([record, row["Id"], str(source), str(destination), policy.model_dump()])
        if self.job.get("context", context) != context:
            reject()
        self.job.update(context=context, source=str(source), destination=str(destination))
        return record, row, source, destination, policy.uid

    async def submit(self, body):
        job = self.load()
        phase = job.get("phase")
        action = body.action
        if action != "check" and job.get("operationId") != body.operationId:
            reject("The selected operation is no longer current.")
        if action == "cancel":
            if phase in ("checking", "copying", "verifying"):
                self.cancel.set()
            elif phase in ("review", "ready"):
                self.change(
                    phase="cancelled", message="Cancelled. Jellyfin still uses the original folder."
                )
            else:
                reject("This operation cannot be cancelled at this stage.")
            return self.report()
        if self.apps.locks[APP].locked() or (self.task and not self.task.done()):
            reject("Wait for the current Jellyfin operation to finish.")
        if self.pending() and action != "recover":
            reject("Resolve the interrupted handover first.")
        if action == "check":
            if phase in ("review", "ready"):
                reject("Finish or cancel the current review before preparing another copy.")
            self.job = {
                "operationId": uuid.uuid4().hex,
                "storageId": body.storageId,
                "folder": body.folder,
            }
            next_phase = "checking"
        elif action == "recover":
            if not self.pending():
                reject()
            next_phase = "recovering"
        else:
            if (
                phase != {"copy": "review", "activate": "ready"}[action]
                or job.get("sha256") != body.sha256
            ):
                reject("The copy or its checksum changed. Review it again.")
            next_phase = "copying" if action == "copy" else "verifying"
        self.cancel = threading.Event()
        self.change(phase=next_phase, message="", processedBytes=0, processedFiles=0)
        self.task = asyncio.create_task(self.run(action))
        return self.report()

    async def run(self, action):
        try:
            async with self.apps.locks[APP]:
                with app_storage_guard(self.apps.state_dir):
                    if action == "recover":
                        await self.recover()
                    else:
                        await self.execute(action)
        except Exception as error:
            message = (
                error.message
                if isinstance(error, DomainError)
                else "Copy could not be verified. Check storage and keep the original."
            )
            phase = (
                "cancelled"
                if isinstance(error, DomainError) and error.code == "app_copy_cancelled"
                else "failed"
            )
            if self.pending():
                phase = "recovery"
                message = "The handover needs recovery. Keep Jellyfin stopped."
            self.change(phase=phase, message=message)

    async def execute(self, action):
        record, row, source, destination, uid = await self.guard()
        job = self.job
        args = (uid, self.cancel, self.progress)
        if action == "check":
            target = list(target_status(destination, uid))
            measurement = await asyncio.to_thread(measure, source, *args)
            needed = (
                measurement["bytes"]
                + RESERVE
                + 4096 * (measurement["files"] + measurement["directories"] + 1)
            )
            self.change(
                **measurement,
                target=target,
                requiredBytes=needed,
                freeBytes=capacity(destination.parent),
            )
            await self.guard()
            if target != list(target_status(destination, uid)):
                reject()
            room(destination, needed)
            if self.cancel.is_set():
                raise DomainError(
                    "app_copy_cancelled", "Cancelled. Jellyfin still uses the original folder.", 409
                )
            self.change(phase="review")
            return

        original = await asyncio.to_thread(measure, source, *args, expected=job)
        if original["snapshot"] != job["snapshot"] or original["root"] != job["root"]:
            reject()
        if action == "copy":
            await self.guard()
            self.change(processedBytes=0, processedFiles=0, partial=True)
            actual = await asyncio.to_thread(
                measure, source, *args, destination=destination, expected=job
            )
            if actual != original:
                reject()
            self.change(phase="verifying", processedBytes=0, processedFiles=0)
        result = await asyncio.to_thread(measure, destination, *args, expected=job)
        if result["sha256"] != job["sha256"] or result["root"] == job["root"]:
            reject("The checksum of the copy differs from the original. Activation was blocked.")
        await self.guard()
        if self.cancel.is_set():
            raise DomainError(
                "app_copy_cancelled", "Cancelled. Jellyfin still uses the original folder.", 409
            )
        if action == "copy":
            self.change(
                phase="ready",
                copySha256=result["sha256"],
                copyRoot=result["root"],
                copySnapshot=result["snapshot"],
                partial=False,
                freeBytes=capacity(destination.parent),
            )
            return
        if result["root"] != job["copyRoot"] or result["snapshot"] != job["copySnapshot"]:
            reject("The copy or its checksum changed. Review it again.")
        self.change(phase="activating")
        await self.activate(record, row, destination)

    async def close(self):
        self.cancel.set()
        if self.task and not self.task.done():
            await asyncio.shield(self.task)

    async def verify_stopped(self, key, plan, allowed):
        row = await self.inspect(key)
        if not row or not _paused(row) or row.get("Name", "").removeprefix("/") not in allowed:
            reject("Container identity or power state changed during the handover.")
        if len(key) == 64 and row.get("Id") != key:
            reject()
        self.apps.verify(row, plan)
        return row

    async def rename(self, key, name):
        return await self.apps.request("POST", f"/containers/{key}/rename?name={name}")

    async def remove_stopped(self, key):
        # Only an exact, stopped, re-inspected container. Never remove a volume.
        await self.apps.request("DELETE", f"/containers/{key}?force=false&v=false")

    def finish(self, phase, message=""):
        self.change(phase=phase, message=message)
        self.journal.unlink()

    async def activate(self, record, row, destination):
        from mediahub.apps.containers import ContainerInstallation

        from agent.resource_control import apply_saved_resources

        spec = ContainerInstallation.model_validate(copy.deepcopy(record["installation"]))
        spec.storageIds["appdata"] = self.job["storageId"]
        # Rebuild from current, approved policy. Never reuse arbitrary Docker options
        # from a caller or switch to a newer image as part of a data copy.
        plan = await self.apps.build_plan(spec, data_folder=self.job["folder"])
        plan["container"]["Image"] = row["Image"]
        plan.update(desiredRunning=False, imageId=row["Image"])
        config = next(
            m["Source"]
            for m in plan["container"]["HostConfig"]["Mounts"]
            if m["Target"] == "/config"
        )
        if config != str(destination):
            reject()
        body = apply_saved_resources(
            copy.deepcopy(plan["container"]), self.apps.state_dir, "org.mediahub.jellyfin"
        )
        op = self.job["operationId"]
        previous = NAME + "-original-" + op
        trial = NAME + "-trial-" + op
        if await self.inspect(previous) or await self.inspect(trial):
            reject("The temporary container name is already in use.")
        await self.guard()
        operation = {"operationId": op, "original": record, "next": plan, "oldId": row["Id"]}
        # A Docker create can succeed even when its reply is lost. A unique
        # marker plus the full approved configuration identifies that trial.
        operation["trialTag"] = body["Labels"][TRIAL] = uuid.uuid4().hex
        save_json(self.journal, operation)
        try:
            created = await self.apps.request("POST", "/containers/create?name=" + trial, body)
            if created.get("Id") == row["Id"] or not re.fullmatch(
                r"[a-f0-9]{64}", created.get("Id", "")
            ):
                reject()
            new = operation["newId"] = created["Id"]
            save_json(self.journal, operation)
            await self.verify_stopped(new, plan, {trial})
            await self.verify_stopped(row["Id"], record, {NAME})
            await self.verify_roots()
            await self.rename(row["Id"], previous)
            await self.rename(new, NAME)
            await self.verify_stopped(new, plan, {NAME})
            await self.verify_stopped(row["Id"], record, {previous})
            await self.verify_roots()
            save_json(self.apps.record_path(APP), plan)
            await self.remove_stopped(row["Id"])
            self.finish("complete")
        except Exception:
            # A dropped reply is ambiguous. Re-resolve the exact IDs before
            # restoring the old name or confirming a completed handover.
            await self.recover()

    async def verify_roots(self):
        from agent.storage_tree import identity

        if not await self.apps.storage_control.storage_verified(self.apps.policy()):
            reject("Approved storage is not verified mounted")
        for key, ident in (("source", "root"), ("destination", "copyRoot")):
            path = Path(self.job[key])
            if (
                path.resolve() != path
                or not path.is_dir()
                or identity(path.lstat()) != self.job[ident]
            ):
                reject()

    async def recover(self):
        action = read_json(self.journal)
        op = action["operationId"]
        if not re.fullmatch(r"[0-9a-f]{32}", op) or self.job["operationId"] != op:
            reject()
        old_id, new_id = action["oldId"], action.get("newId")
        if not re.fullmatch("[a-f0-9]{64}", old_id) or (
            new_id is not None and (new_id == old_id or not re.fullmatch("[a-f0-9]{64}", new_id))
        ):
            reject()
        original, plan = action["original"], action["next"]
        current = read_json(self.apps.record_path(APP))
        if current not in (original, plan):
            reject()
        trial = NAME + "-trial-" + op
        backup = NAME + "-original-" + op
        old = await self.inspect(old_id)
        if old is None:
            if current != plan or not new_id:
                reject()
            await self.verify_stopped(new_id, plan, {NAME})
            self.finish("complete")
            return
        await self.verify_stopped(old_id, original, {NAME, backup})
        if not new_id:
            candidate = await self.inspect(trial)
            if candidate:
                tag = action.get("trialTag", "")
                if (
                    not re.fullmatch(r"[a-f0-9]{32}", tag)
                    or candidate.get("Config", {}).get("Labels", {}).get(TRIAL) != tag
                    or not re.fullmatch(r"[a-f0-9]{64}", candidate.get("Id", ""))
                    or candidate["Id"] == old_id
                ):
                    reject("The staging identity could not be verified. Keep Jellyfin stopped.")
                new_id = candidate["Id"]
        if new_id and await self.inspect(new_id):
            await self.verify_stopped(new_id, plan, {NAME, trial})
            await self.remove_stopped(new_id)
        if old["Name"].removeprefix("/") != NAME:
            if await self.inspect(NAME):
                reject()
            await self.rename(old_id, NAME)
        await self.verify_stopped(old_id, original, {NAME})
        save_json(self.apps.record_path(APP), original)
        self.finish(
            "restored", "The previous configuration was restored. Both folders have been kept."
        )
