from fastapi import APIRouter, Depends, Request
from sqlalchemy import select

from mediahub.api import administrator, result, services
from mediahub.apps.containers import (
    CONTAINER_APPS,
    INSTALLABLE_CONTAINER_APPS,
    ContainerInstallation,
    ContainerInstallRequest,
)
from mediahub.apps.remote_registry import register_remote_apps
from mediahub.apps.storage_copy import StorageCopyCommand
from mediahub.db import InstalledApp, Setting
from mediahub.errors import DomainError

router = APIRouter(prefix="/container-apps", dependencies=[Depends(administrator)])


def target(request, host):
    if request.url.scheme != "https":
        raise DomainError("https_required", "Use HTTPS to install container apps", 403)
    client = services(request).hosts.client(host)
    if not client.trusted_transport:
        raise DomainError("agent_tls_required", "A trusted HTTPS Agent is required", 409)
    return client


def known_app(app):
    if app not in CONTAINER_APPS:
        raise DomainError("not_found", "Container app not found", 404)


def installable_app(app):
    known_app(app)
    if app not in INSTALLABLE_CONTAINER_APPS:
        raise DomainError("app_retired", "This app is no longer available for installation", 409)


COPY_PATH = "/v1/container-apps/jellyfin/storage-copy"


def copy_binding(request):
    svc = services(request)
    svc.setup.require_complete()
    with svc.sessions() as db:
        binding = db.scalar(select(Setting).where(Setting.key == "container_installation_jellyfin"))
        installed = db.scalar(
            select(InstalledApp).where(InstalledApp.package_id == "org.mediahub.jellyfin")
        )
        if (
            not binding
            or not installed
            or binding.value.get("installationId") != "mediahub-jellyfin"
        ):
            return None
        return target(request, binding.value["hostId"]), installed.id


@router.get("/jellyfin/storage-copy")
async def copy_status(request: Request):
    binding = copy_binding(request)
    if not binding:
        return result({"installed": False})
    client, app_id = binding
    return result({**await client.request("GET", COPY_PATH), "appId": app_id})


@router.post("/jellyfin/storage-copy", status_code=202)
async def copy_action(request: Request, body: StorageCopyCommand):
    binding = copy_binding(request)
    if not binding:
        raise DomainError(
            "not_installed", "Install Jellyfin in MediaHub before copying its data.", 409
        )
    client, _ = binding
    response = await client.request("POST", COPY_PATH, body.model_dump(exclude_unset=True))
    services(request).events.record(
        "storage.copy_" + body.action, "storage", "Jellyfin app data operation accepted"
    )
    return result(response)


@router.get("/{app}/install-options")
async def options(app: str, request: Request, host: str = "local"):
    target(request, host)
    installable_app(app)
    return result(
        await target(request, host).request("GET", f"/v1/container-apps/{app}/install-options")
    )


@router.post("/install-plan")
async def plan(body: ContainerInstallation, request: Request):
    target(request, body.hostId)
    installable_app(body.app)
    return result(
        await target(request, body.hostId).request(
            "POST", "/v1/container-apps/install-plan", body.model_dump(exclude_none=True)
        )
    )


@router.post("/install", status_code=202)
async def install(body: ContainerInstallRequest, request: Request):
    svc, spec = services(request), body.installation
    svc.setup.require_complete()
    target(request, spec.hostId)
    installable_app(spec.app)
    with svc.sessions() as db:
        existing = db.scalar(
            select(Setting).where(Setting.key == "container_installation_" + spec.app)
        )
        if existing and existing.value["hostId"] != spec.hostId:
            raise DomainError(
                "installation_exists", "Remove the existing installation before changing host", 409
            )
    response = await target(request, spec.hostId).request(
        "POST", "/v1/container-apps/install", body.model_dump(exclude_none=True)
    )
    package = "org.mediahub." + spec.app
    with svc.sessions.begin() as db:
        binding_key = "container_installation_" + spec.app
        values = {**spec.model_dump(), "installationId": "mediahub-" + spec.app}
        binding = db.scalar(select(Setting).where(Setting.key == binding_key))
        if binding is None:
            db.add(Setting(key=binding_key, value=values))
        else:
            binding.value = values
        installed = db.scalar(select(InstalledApp).where(InstalledApp.package_id == package))
        if installed is None:
            db.add(
                InstalledApp(
                    package_id=package,
                    name=CONTAINER_APPS[spec.app]["name"],
                    version="0.1.0",
                    state="starting",
                    is_mock=False,
                )
            )
        else:
            installed.state, installed.is_mock = "starting", False
    register_remote_apps(svc)
    svc.events.record(
        "app.install_requested", package, "Container installation accepted; verification pending"
    )
    return result(response)


@router.get("/{app}/status")
async def status(app: str, request: Request):
    known_app(app)
    svc = services(request)
    with svc.sessions() as db:
        binding = db.scalar(select(Setting).where(Setting.key == "container_installation_" + app))
        if binding is None:
            raise DomainError("not_installed", "Install this app first", 409)
        host = binding.value["hostId"]
        installation = dict(binding.value)
    report = await target(request, host).request("GET", f"/v1/container-apps/{app}/status")
    if app == "jellyfin" and report.get("activeAppDataId"):
        installation["storageIds"] = {
            **installation.get("storageIds", {}),
            "appdata": report["activeAppDataId"],
        }
    return result({**report, "installation": installation})
