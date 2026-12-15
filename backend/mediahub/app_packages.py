"""Administrator interface for the host's reviewed optional app packages."""

import json
import os
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import Field
from starlette.responses import JSONResponse

from mediahub.api import administrator, result, services
from mediahub.apps.plex_gpu_cleanup import AdapterVersions
from mediahub.contracts import StrictModel
from mediahub.errors import DomainError
from mediahub.package_catalog import APPS
from mediahub.package_runtime import SERVICES, observe_package
from mediahub.platform_update_runtime import RUNNING

App = Literal["plex-gpu-transcoder", "video-downloader", "mediaupload"]
router = APIRouter(prefix="/app-packages", dependencies=[Depends(administrator)])


class Selection(StrictModel):
    confirmedCatalog: str = Field(pattern=r"^[a-f0-9]{64}$")
    libraryLocation: str = Field(default="", max_length=100, pattern=r"^[A-Za-z0-9_-]*$")
    location: str = Field(default="", max_length=100, pattern=r"^[A-Za-z0-9_-]*$")


def status(root: Path, app: App):
    path = root / ("package-" + app + ".json")
    saved = json.loads(path.read_text()) if path.is_file() else {}
    for pending in [root / "request.json", *root.glob("package-running-*.json")]:
        try:
            job = json.loads(pending.read_text())
        except FileNotFoundError:
            continue
        if job.get("action") == "app_package" and job.get("app") == app:
            if job.get("operationId") != saved.get("operationId"):
                return {"state": "queued", "operationId": job["operationId"]}
    return {
        k: v for k, v in saved.items() if k in ("state", "version", "message", "operationId", "url")
    } or {"state": "ready"}


def details(app: App, request: Request):
    updater = services(request).platform_update
    enabled = updater.available and updater._host_capability("publicAppPackages")
    return result(
        {
            "available": enabled,
            "firstLogin": enabled and (updater.root / ("first-login-" + app + ".json")).is_file(),
            **(status(updater.root, app) if enabled else {"state": "unavailable"}),
        }
    )


def catalog_host(updater):
    return updater.available and all(
        updater._host_capability(key) for key in ("publicAppPackages", "signedAppCatalog")
    )


def installed_versions(updater):
    if not updater.available:
        return {}
    return {app: status(updater.root, app).get("version") for app in APPS}


async def catalog_response(request, force):
    svc = services(request)
    svc.setup.require_complete()
    ready = catalog_host(svc.platform_update)
    if ready or force:
        await svc.package_catalog.refresh(force=force)
    return result(svc.package_catalog.status(ready, installed_versions(svc.platform_update)))


@router.get("/catalog")
async def catalog(request: Request):
    return await catalog_response(request, False)


@router.post("/catalog/refresh")
async def catalog_refresh(request: Request):
    return await catalog_response(request, True)


@router.get("/video-downloader/activity")
async def video_activity(request: Request):
    from mediahub.storage_control import host_request

    svc = services(request)
    svc.setup.require_complete()
    if not svc.platform_update._host_capability("storageController"):
        raise DomainError(
            "host_unavailable", "Update the Linux MediaHub host to enable app installation.", 409
        )
    info = await host_request(svc, "GET", "/video-activity")
    if any(type(info.get(k)) is not int or info[k] < 0 for k in ("running", "waiting")):
        raise DomainError("video_queue_unknown", "Check the Video Downloader queue and retry.", 409)
    return result({"running": info["running"], "waiting": info["waiting"]})


@router.post("/plex-gpu-transcoder/compatibility")
async def compatibility(request: Request):
    from mediahub.storage_control import host_request

    svc = services(request)
    svc.setup.require_complete()
    if not svc.platform_update._host_capability("storageController"):
        raise DomainError(
            "host_unavailable", "Update the Linux MediaHub host to enable app installation.", 409
        )
    from mediahub.container_apps_api import target

    info = await host_request(svc, "POST", "/install-check/plex-gpu-transcoder", {})
    try:
        report = await target(request, "local").request("GET", "/v1/plex/status")
        count = report["plex"].get("activeStreams")
        info["active"] = count if type(count) is int and count >= 0 else None
    except (DomainError, KeyError, TypeError, AttributeError):
        info["active"] = None
    return result(info)


@router.post("/plex-gpu-transcoder/versions")
async def gpu_versions(body: AdapterVersions, request: Request):
    from mediahub.plex_api import account_target

    if request.url.scheme != "https":
        raise DomainError("https_required", "Use HTTPS to check adapter versions", 403)
    services(request).setup.require_complete()
    return result(
        await account_target(request).request("POST", "/v1/plex-gpu/versions", body.model_dump())
    )


@router.get("/{app}")
async def package_details(app: App, request: Request):
    response = details(app, request)
    data = response["data"]
    if data["available"] and app in SERVICES:
        data.update(await observe_package(services(request), app, data))
    return response


@router.post("/{app}", status_code=202, name="queue")
async def checked_queue(app: App, body: Selection, request: Request):
    svc = services(request)
    svc.setup.require_complete()
    await svc.package_catalog.approve(
        app,
        body.confirmedCatalog,
        catalog_host(svc.platform_update),
        installed_versions(svc.platform_update),
    )
    if svc.platform_update._host_capability("storageController"):
        from mediahub.storage_control import host_request

        await host_request(svc, "POST", "/install-check/" + app, {"location": body.location})
    return queue(app, body, request)


def queue(app: App, body: Selection, request: Request):
    svc = services(request)
    svc.setup.require_complete()
    updater = svc.platform_update
    if not catalog_host(updater):
        raise DomainError(
            "app_packages_unavailable",
            "Update the Linux MediaHub host to enable app installation.",
            409,
        )
    operation = uuid.uuid4().hex
    root = updater.root
    if any(root.glob("package-running-*.json")) or updater.status()["state"] in RUNNING:
        raise DomainError("host_busy", "Wait for the current host operation to finish.", 409)
    job = {
        "action": "app_package",
        "app": app,
        "operationId": operation,
        "location": body.location,
        "confirmedCatalog": body.confirmedCatalog,
    }
    if body.libraryLocation:
        if app != "mediaupload":
            raise DomainError("library_unavailable", "Select MediaUpload for library export", 422)
        job["libraryLocation"] = body.libraryLocation
    path = root / ("package-request-" + operation)
    try:
        with path.open("x") as f:
            json.dump(job, f)
        path.chmod(0o600)
        os.link(path, root / "request.json")
    except FileExistsError:
        raise DomainError(
            "host_busy", "Wait for the current host operation to finish.", 409
        ) from None
    finally:
        path.unlink(missing_ok=True)
    return result({"state": "queued", "operationId": operation})


@router.post("/{app}/first-login")
def first_login(app: App, request: Request):
    root = services(request).platform_update.root
    if root is None:
        raise DomainError("first_login_used", "The setup details have already been opened.", 409)
    claim = root / ("claimed-login-" + uuid.uuid4().hex)
    try:
        (root / ("first-login-" + app + ".json")).rename(claim)
    except FileNotFoundError:
        raise DomainError(
            "first_login_used", "The setup details have already been opened.", 409
        ) from None
    try:
        value = json.loads(claim.read_text())
        return JSONResponse(result(value), headers={"Cache-Control": "no-store"})
    finally:
        claim.unlink(missing_ok=True)
