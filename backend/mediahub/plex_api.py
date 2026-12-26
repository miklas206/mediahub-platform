"""Plex module installation. All mutations use authenticated, CSRF-protected HTTPS."""

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select

from mediahub.api import administrator, result, services
from mediahub.apps.kometa import KometaCommand
from mediahub.apps.plex import (
    PlexAccountClaim,
    PlexInstallation,
    PlexInstallRequest,
    PlexLibraryCreate,
    PlexLibraryEdit,
    PlexLibraryRemove,
)
from mediahub.apps.remote_registry import register_remote_apps
from mediahub.db import InstalledApp, Setting
from mediahub.errors import DomainError

router = APIRouter(prefix="/plex", dependencies=[Depends(administrator)])


def target(request, host="local"):
    if request.url.scheme != "https":
        raise DomainError("https_required", "Use HTTPS to configure Plex", 403)
    client = services(request).hosts.client(host)
    if not client.trusted_transport:
        raise DomainError("agent_tls_required", "Plex requires a trusted HTTPS Agent", 409)
    return client


@router.get("/install-options")
async def options(request: Request, host: str = "local"):
    return result(await target(request, host).request("GET", "/v1/plex/install-options"))


@router.post("/install-plan")
async def plan(body: PlexInstallation, request: Request):
    return result(
        await target(request, body.hostId).request(
            "POST", "/v1/plex/install-plan", body.model_dump()
        )
    )


@router.get("/install-status")
async def install_status(request: Request):
    svc = services(request)
    with svc.sessions() as db:
        binding = db.scalar(select(Setting).where(Setting.key == "plex_installation"))
        app = db.scalar(select(InstalledApp).where(InstalledApp.package_id == "org.mediahub.plex"))
        if binding is None or (app is not None and app.state == "uninstalled"):
            return result({"operation": {"state": "idle"}})
        host = binding.value["hostId"]
    return result(await target(request, host).request("GET", "/v1/plex/install-status"))


@router.post("/install", status_code=202)
async def install(body: PlexInstallRequest, request: Request):
    svc = services(request)
    svc.setup.require_complete()
    payload = body.model_dump()
    if body.claimToken:
        payload["claimToken"] = body.claimToken.get_secret_value()
    response = await target(request, body.installation.hostId).request(
        "POST", "/v1/plex/install", payload
    )
    with svc.sessions.begin() as db:
        binding = db.scalar(select(Setting).where(Setting.key == "plex_installation"))
        if binding is None:
            db.add(Setting(key="plex_installation", value=body.installation.model_dump()))
        else:
            binding.value = body.installation.model_dump()
        app = db.scalar(select(InstalledApp).where(InstalledApp.package_id == "org.mediahub.plex"))
        if app is None:
            db.add(
                InstalledApp(
                    package_id="org.mediahub.plex",
                    name="Plex",
                    version="unknown",
                    state="starting",
                    is_mock=False,
                )
            )
        else:
            app.state, app.is_mock = "starting", False
    register_remote_apps(svc)
    svc.events.record(
        "app.installed", "org.mediahub.plex", "Plex installation started; media preserved"
    )
    return result(response)


async def installed_action(request, action):
    svc = services(request)
    with svc.sessions() as db:
        binding = db.scalar(select(Setting).where(Setting.key == "plex_installation"))
        if binding is None:
            raise DomainError("plex_not_installed", "Install Plex first", 409)
        host = binding.value["hostId"]
    response = await target(request, host).request("POST", "/v1/plex/" + action)
    svc.events.record("plex." + action, "org.mediahub.plex", "Plex " + action + " requested")
    return result(response)


@router.post("/update", status_code=202)
async def update(request: Request):
    return await installed_action(request, "update")


@router.post("/rollback")
async def rollback(request: Request):
    return await installed_action(request, "rollback")


def account_target(request):
    svc = services(request)
    with svc.sessions() as db:
        binding = db.scalar(select(Setting).where(Setting.key == "plex_installation"))
        app = db.scalar(select(InstalledApp).where(InstalledApp.package_id == "org.mediahub.plex"))
        if not binding or not app or app.state in {"uninstalled", "removing"}:
            raise DomainError("plex_not_installed", "Install Plex first", 409)
        host = binding.value["hostId"]
    return target(request, host)


@router.get("/account")
async def account_status(request: Request):
    from mediahub.app_settings import saved_address

    reply = await account_target(request).request("GET", "/v1/plex/account")
    address = saved_address(services(request), "org.mediahub.plex") or reply.get("localUrl")
    return result(
        {**reply, "openUrl": address.rstrip("/") + "/web/index.html" if address else None}
    )


@router.post("/account", status_code=202)
async def claim_account(body: PlexAccountClaim, request: Request):
    return result(
        await account_target(request).request(
            "POST", "/v1/plex/account", {"claimToken": body.claimToken.get_secret_value()}
        )
    )


@router.get("/libraries")
async def libraries(request: Request):
    return result(await account_target(request).request("GET", "/v1/plex/libraries"))


@router.get("/library-folders")
async def library_folders(request: Request, path: str):
    from urllib.parse import urlencode

    if len(path) > 2048:
        raise DomainError(
            "plex_folder_denied", "Choose a folder inside Plex's assigned media storage", 403
        )
    return result(
        await account_target(request).request(
            "GET", "/v1/plex/library-folders?" + urlencode({"path": path})
        )
    )


@router.post("/libraries")
async def create_library(body: PlexLibraryCreate, request: Request):
    services(request).setup.require_complete()
    return result(
        await account_target(request).request("POST", "/v1/plex/libraries", body.model_dump())
    )


@router.put("/libraries/{identifier}")
async def edit_library(identifier: str, body: PlexLibraryEdit, request: Request):
    import re

    if not re.fullmatch(r"[0-9]{1,20}", identifier):
        raise DomainError("plex_library_invalid", "Invalid Plex library", 422)
    services(request).setup.require_complete()
    return result(
        await account_target(request).request(
            "PUT", "/v1/plex/libraries/" + identifier, body.model_dump()
        )
    )


@router.delete("/libraries/{identifier}")
async def remove_library(identifier: str, body: PlexLibraryRemove, request: Request):
    import re

    if not re.fullmatch(r"[0-9]{1,20}", identifier):
        raise DomainError("plex_library_invalid", "Invalid Plex library", 422)
    services(request).setup.require_complete()
    return result(
        await account_target(request).request(
            "DELETE", "/v1/plex/libraries/" + identifier, body.model_dump()
        )
    )


@router.get("/kometa")
async def kometa_status(request: Request):
    return result(await account_target(request).request("GET", "/v1/plex/kometa"))


@router.post("/kometa")
async def kometa_command(request: Request, body: KometaCommand):
    data = body.model_dump()
    if body.key:
        data["key"] = body.key.get_secret_value()
    return result(await account_target(request).request("POST", "/v1/plex/kometa", data))
