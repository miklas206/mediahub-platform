import asyncio
import secrets
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import Field
from sqlalchemy import text

from mediahub import __version__
from mediahub.auth import COOKIE
from mediahub.contracts import (
    PlatformSettings,
    StorageInput,
    StrictModel,
    UserPreferences,
)
from mediahub.errors import DomainError
from mediahub.logging import recent_logs
from mediahub.network import cookie_options

router = APIRouter()


def result(data):
    return {"data": data, "error": None, "metadata": {"version": __version__}}


def services(request: Request):
    return request.app.state.services


def authenticated(request: Request):
    svc = services(request)
    user = svc.auth.authenticate(request.cookies.get(COOKIE))
    path = request.url.path.removeprefix("/api/v1").removeprefix("/api")
    if user.get("role") != "administrator":
        own_paths = {"/auth/me", "/auth/logout", "/auth/preferences", "/apps", "/app-overview"}
        if path.startswith("/apps/"):
            parts = path.split("/")
            if request.method != "GET" or (len(parts) > 3 and parts[3] not in {"health", "open"}):
                raise DomainError("administrator_required", "Administrator access is required", 403)
            app = svc.apps.get(parts[2])
            svc.auth.app_role(user["id"], app["packageId"])
        elif (
            path not in own_paths
            and not path.startswith("/security")
            and not path.startswith("/sso/")
        ):
            raise DomainError("administrator_required", "Administrator access is required", 403)
    if user.get("totpRequired") and not user.get("totpEnabled"):
        path = request.url.path.removeprefix("/api/v1").removeprefix("/api")
        if not (
            path.startswith("/security")
            or path in {"/auth/me", "/auth/logout", "/auth/preferences"}
        ):
            raise DomainError(
                "enrollment_required", "Set up two-factor authentication to continue", 403
            )
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        csrf = request.headers.get("x-mediahub-csrf", "")
        if not secrets.compare_digest(csrf, user["csrf"]):
            raise DomainError(
                "csrf_rejected", "Session verification failed. Reload and try again.", 403
            )
    return user


def administrator(user=Depends(authenticated)):
    if user.get("role") != "administrator":
        raise DomainError("administrator_required", "Administrator access is required", 403)
    return user


class Credentials(StrictModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=256)
    secondFactor: str = Field(default="", max_length=32)


class PathRequest(StrictModel):
    path: str = Field(min_length=1, max_length=4096)


class ManagedUser(StrictModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(default="", max_length=256)
    role: Literal["administrator", "user"] | None = None
    appRoles: dict[str, Literal["administrator", "user", "viewer", "denied"]] | None = None
    language: Literal["en", "da"] | None = None


@router.get("/users")
async def users(request: Request, user=Depends(administrator)):
    return result(services(request).auth.users())


@router.post("/users")
async def create_user(body: ManagedUser, request: Request, user=Depends(administrator)):
    return result(
        services(request).auth.save_user(
            body.username,
            body.password,
            role=body.role,
            app_roles=body.appRoles,
            language=body.language,
        )
    )


@router.put("/users/{user_id}")
async def update_user(
    user_id: str, body: ManagedUser, request: Request, user=Depends(administrator)
):
    return result(
        services(request).auth.save_user(
            body.username, body.password, user_id, body.role, body.appRoles, body.language
        )
    )


@router.delete("/users/{user_id}")
async def delete_user(user_id: str, request: Request, user=Depends(administrator)):
    services(request).auth.delete_user(user_id, user["id"])
    return result({"deleted": True})


class GitHubTokenRequest(StrictModel):
    token: str = Field(min_length=20, max_length=512)


class RemoveRuntimeRequest(StrictModel):
    confirmedInstallationId: str = Field(min_length=1, max_length=80)


@router.get("/health")
async def health(request: Request):
    with services(request).sessions() as db:
        db.execute(text("SELECT 1"))
    return result({"status": "healthy", "version": __version__})


@router.get("/auth/status")
async def auth_status(request: Request, include_session: bool = False):
    """Public bootstrap. Only an absent or expired session maps to an anonymous user."""
    svc = services(request)
    if not include_session:
        return result({"needsSetup": svc.auth.needs_setup()})
    state = svc.setup.state()
    identity = None
    try:
        user = svc.auth.authenticate(request.cookies.get(COOKIE))
    except DomainError as exc:
        if exc.status != 401 or exc.code != "unauthorized":
            raise
    else:
        identity = {**user, **svc.settings.user_preferences(user["id"]).model_dump()}
    return result(
        {
            "user": identity,
            "needsSetup": identity is None and svc.auth.needs_setup(),
            "setupRequired": state["setup_required"],
            "defaultLanguage": svc.settings.default_language,
        }
    )


@router.post("/auth/login")
async def login(body: Credentials, request: Request, response: Response):
    svc = services(request)
    cookies = cookie_options(request, svc.config)
    client = request.client.host if request.client else "local"
    token, user = svc.auth.login(body.username, body.password, client, body.secondFactor)
    response.set_cookie(
        COOKIE,
        token,
        **cookies,
        max_age=svc.config.session_hours * 3600,
    )
    return result({**user, **svc.settings.user_preferences(user["id"]).model_dump()})


@router.get("/auth/me")
async def me(request: Request, user=Depends(authenticated)):
    return result({**user, **services(request).settings.user_preferences(user["id"]).model_dump()})


@router.put("/auth/preferences")
async def save_user_preferences(
    body: UserPreferences, request: Request, user=Depends(authenticated)
):
    saved = services(request).settings.save_user_preferences(user["id"], body)
    return result(saved.model_dump())


@router.post("/auth/logout")
async def logout(request: Request, response: Response, user=Depends(authenticated)):
    services(request).auth.logout(request.cookies[COOKIE])
    response.delete_cookie(COOKIE, path="/")
    return result({"signedOut": True})


@router.get("/system/status")
async def system_status(request: Request, user=Depends(authenticated)):
    return result(services(request).snapshot)


@router.get("/cloudflare/status")
async def cloudflare_status(
    request: Request, refresh: bool = Query(default=False), user=Depends(authenticated)
):
    return result(await services(request).cloudflare_tunnel.status(force=refresh))


async def _apps_with_health(svc, listing=None, *, include_runtime=False):
    slots = asyncio.Semaphore(8)

    async def with_health(app):
        async with slots:
            details = {}
            if include_runtime:
                from mediahub.app_settings import controls, runtime_summary

                details = {**await runtime_summary(svc, app), "controls": controls(svc, app)}
            return {**app, **details, "health": (await svc.apps.health(app["id"])).model_dump()}

    return await asyncio.gather(
        *(
            with_health(app)
            for app in (svc.apps.list() if listing is None else listing)
            if app.get("packageId") != "org.mediahub.cloudflared"
        )
    )


@router.get("/apps")
async def apps(
    request: Request,
    include_health: Annotated[bool, Query()] = True,
    user=Depends(authenticated),
    only: Annotated[str | None, Query(min_length=1, max_length=150)] = None,
):
    svc = services(request)
    if only is not None and user["role"] != "administrator":
        raise DomainError("forbidden", "Administrator access required.", 403)
    listing = [app for app in svc.apps.list() if app["packageId"] != "org.mediahub.cloudflared"]
    registered = {app["packageId"] for app in listing}
    if only is not None:
        listing = [app for app in listing if app["id"] == only]
    from mediahub.app_settings import saved_address

    listing = [
        {
            **app,
            "externalUrl": saved_address(svc, app["packageId"]),
            "localUrl": svc.config.operator_app_urls.get(app["packageId"]),
        }
        for app in listing
    ]
    registered_apps = listing
    listing = [
        {**app, "ssoSupported": app["packageId"] in svc.config.sso_app_urls} for app in listing
    ]
    for package_id, origin in svc.config.sso_app_urls.items():
        from mediahub.managed_apps import unavailable

        if only is not None and package_id != only:
            continue
        if unavailable(svc, package_id):
            continue
        origin = saved_address(svc, package_id) or origin
        if package_id not in registered:
            connected = {
                "id": package_id,
                "packageId": package_id,
                "name": {
                    "org.mediahub.mediaseed": "MediaSeed",
                    "org.mediahub.mediavpn": "MediaVPN",
                }[package_id],
                "version": "connected",
                "state": "registered",
                "isMock": False,
                "ssoSupported": True,
                "openUrl": origin + "/auth/hub/start",
            }
            connected.update(
                localUrl=svc.config.operator_app_urls.get(package_id),
                externalUrl=saved_address(svc, package_id),
            )
            if include_health:
                from mediahub.mediaseed_api import available

                private_origin = svc.config.operator_app_urls.get(package_id)
                healthy = bool(private_origin) and await available(
                    private_origin, svc.config.agent_ca_file
                )
                connected["health"] = {
                    "status": "healthy" if healthy else "unknown",
                    "summary": "App available" if healthy else "Check connection",
                    "checks": [],
                }
            listing.append(connected)
    if "org.mediahub.fjordhub" not in registered and only in (None, "org.mediahub.fjordhub"):
        from sqlalchemy import select

        from mediahub.db import ExternalIntegration

        with svc.sessions() as db:
            integration = db.scalar(
                select(ExternalIntegration).where(
                    ExternalIntegration.provider == "fjordhub",
                    ExternalIntegration.enabled.is_(True),
                )
            )
            if integration:
                snapshot = integration.snapshot or {}
                listing.append(
                    {
                        "id": "org.mediahub.fjordhub",
                        "packageId": "org.mediahub.fjordhub",
                        "name": "FjordHub",
                        "version": "connected",
                        "state": "connected",
                        "isMock": False,
                        "localUrl": integration.base_url,
                        "externalUrl": saved_address(svc, "org.mediahub.fjordhub"),
                        "detailPath": f"/integrations/{integration.id}",
                        **(
                            {"observedAt": snapshot["checked_at"]}
                            if type(snapshot.get("checked_at")) is int
                            else {}
                        ),
                        **(
                            {
                                "health": {
                                    "status": "healthy"
                                    if snapshot.get("status") == "online"
                                    and not snapshot.get("stale")
                                    else "unknown",
                                    "summary": "Connected"
                                    if snapshot.get("status") == "online"
                                    and not snapshot.get("stale")
                                    else "Status unavailable",
                                    "checks": [],
                                }
                            }
                            if include_health
                            else {}
                        ),
                    }
                )
    if user["role"] != "administrator":
        visible = []
        for app in listing:
            try:
                svc.auth.app_role(user["id"], app["packageId"])
            except DomainError:
                continue
            visible.append(app)
        return result(visible)
    if include_health:
        health = {
            app["id"]: app
            for app in await _apps_with_health(svc, registered_apps, include_runtime=True)
        }
        listing = [{**app, **health.get(app["id"], {})} for app in listing]
    return result(listing)


@router.get("/apps/{app_id}")
async def app_detail(app_id: str, request: Request, user=Depends(authenticated)):
    return result(services(request).apps.get(app_id))


@router.get("/apps/{app_id}/health")
async def app_health(app_id: str, request: Request, user=Depends(authenticated)):
    return result((await services(request).apps.health(app_id)).model_dump())


@router.get("/apps/{app_id}/runtime")
async def app_runtime(app_id: str, request: Request, user=Depends(authenticated)):
    adapter = services(request).apps.adapter(app_id)
    if not hasattr(adapter, "definition"):
        raise DomainError("runtime_unavailable", "This app has no remote runtime view", 404)
    svc = services(request)
    report = await adapter.status()
    operator_url = svc.config.operator_app_urls.get(adapter.definition.package_id)
    if adapter.definition.package_id == "org.mediahub.plex-gpu-transcoder":
        operator_url = report.get("url")
    if adapter.definition.package_id == "org.mediahub.plex":
        from mediahub.app_settings import saved_address

        operator_url = saved_address(svc, adapter.definition.package_id) or report.get("url")
        if operator_url:
            operator_url = operator_url.rstrip("/") + "/web/index.html"
    return result(
        {"view": adapter.definition.view_id, "report": report, "operatorUrl": operator_url}
    )


@router.post("/apps/{app_id}/actions/{action}")
async def app_action(
    app_id: str,
    action: Literal["start", "stop", "restart", "restart-vpn", "restart-qbittorrent", "test-vpn"],
    request: Request,
    user=Depends(administrator),
):
    return result({"state": await services(request).apps.action(app_id, action)})


@router.get("/apps/{app_id}/logs")
async def app_logs(app_id: str, request: Request, user=Depends(authenticated)):
    from mediahub.apps.remote_status import RuntimeEvent

    payload = await services(request).apps.adapter(app_id).logs()
    return result(
        {
            "entries": [
                RuntimeEvent.model_validate(row).model_dump()
                for row in payload.get("entries", [])[-100:]
            ]
        }
    )


@router.post("/apps/{app_id}/update-check")
async def app_update_check(app_id: str, request: Request, user=Depends(administrator)):
    svc = services(request)
    checked = await svc.apps.adapter(app_id).updateCheck()
    await svc.updates.record_app(svc.apps.get(app_id), checked)
    return result(checked)


@router.post("/apps/{app_id}/uninstall")
async def remove_runtime(
    app_id: str, body: RemoveRuntimeRequest, request: Request, user=Depends(administrator)
):
    from mediahub.app_removal import remove_app

    return result(await remove_app(services(request), app_id, body.confirmedInstallationId))


@router.post("/apps/{app_id}/update")
async def update_managed_app(app_id: str, request: Request, user=Depends(administrator)):
    from mediahub.managed_apps import ManagedAdapter

    adapter = services(request).apps.adapter(app_id)
    if not isinstance(adapter, ManagedAdapter):
        raise DomainError("unsupported_update", "This app has no independent managed updater", 409)
    return result(await adapter.update(await adapter.updateCheck()))


@router.get("/apps/{app_id}/update-operation")
async def managed_app_update_operation(app_id: str, request: Request, user=Depends(administrator)):
    from mediahub.managed_apps import ManagedAdapter

    adapter = services(request).apps.adapter(app_id)
    if not isinstance(adapter, ManagedAdapter):
        raise DomainError("unsupported_update", "This app has no independent managed updater", 409)
    return result(await adapter.update_operation())


@router.get("/apps/{app_id}/uninstall")
async def uninstall_status(app_id: str, request: Request, user=Depends(administrator)):
    from mediahub.app_removal import removal_status

    return result(await removal_status(services(request), app_id))


@router.get("/storage")
async def storage(request: Request, user=Depends(authenticated)):
    return result(services(request).storage.list())


@router.post("/storage/validate")
async def storage_validate(body: PathRequest, request: Request, user=Depends(authenticated)):
    return result(services(request).storage.validate(body.path))


@router.post("/storage", status_code=201)
async def storage_register(body: StorageInput, request: Request, user=Depends(authenticated)):
    return result(services(request).storage.register(body))


@router.get("/activity", include_in_schema=False)
@router.get("/events/history")
async def activity(
    request: Request, limit: int | None = Query(None, ge=1, le=100), user=Depends(authenticated)
):
    svc = services(request)
    return result(svc.events.activity(limit or svc.settings.get().activity_page_size))


@router.get("/settings")
async def settings(request: Request, user=Depends(authenticated)):
    return result(services(request).settings.get().model_dump())


@router.get("/updates/platform")
async def platform_update(request: Request, user=Depends(authenticated)):
    svc = services(request)
    checked = await svc.updates.check_platform()
    checked["installReady"] = svc.platform_update.ready(checked)
    checked["fastUpdateAvailable"] = (
        checked.get("updateMethod") == "source" and svc.platform_update.fast_available
    )
    if checked.get("updateMethod") == "source" and not svc.platform_update.source_available:
        checked["message"] = (
            "Source update found. Enable source-build support on the host updater first."
        )
    if checked.get("sourceChannel") == "main" and not svc.platform_update.commit_available:
        checked["message"] = "Main-branch updates need a one-time host updater refresh."
    await svc.updates.record_platform(checked)
    return result(checked)


@router.post("/updates/platform/install", status_code=202)
async def install_platform_update(request: Request, user=Depends(administrator)):
    svc = services(request)
    checked = await svc.updates.check_platform()
    return result(await svc.platform_update.install(checked))


@router.get("/updates/platform/operation")
async def platform_update_operation(request: Request, user=Depends(authenticated)):
    return result(services(request).platform_update.status())


@router.get("/updates/summary")
async def update_summary(request: Request, user=Depends(authenticated)):
    return result(services(request).updates.summary())


@router.get("/maintenance")
async def maintenance_status(request: Request, user=Depends(administrator)):
    return result(services(request).platform_update.maintenance_status())


class CleanupApproval(StrictModel):
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    checkedAt: int = Field(strict=True, ge=1)
    confirm: bool = Field(strict=True)


@router.post("/maintenance/cleanup", status_code=202)
async def approve_cleaning(request: Request, body: CleanupApproval, user=Depends(administrator)):
    if not body.confirm:
        raise DomainError("maintenance_confirmation", "Confirm the reviewed cleanup first.", 409)
    return result(
        services(request).platform_update.start_maintenance(body.revision, body.checkedAt)
    )


@router.post("/maintenance", status_code=202)
async def run_maintenance(request: Request, user=Depends(administrator)):
    return result(services(request).platform_update.start_maintenance())


@router.post("/updates/check")
async def check_all_updates(request: Request, user=Depends(administrator)):
    return result(await services(request).updates.check_all())


class StartUpdateQueue(StrictModel):
    requestId: UUID
    ids: list[str] = Field(min_length=1, max_length=50)


@router.post("/updates/queue", status_code=202)
async def start_update_queue(body: StartUpdateQueue, request: Request, user=Depends(administrator)):
    if request.url.scheme != "https":
        raise DomainError("https_required", "Use HTTPS to start an update queue", 403)
    return result(await services(request).update_queue.start(body.ids, body.requestId))


@router.post("/updates/queue/{request_id}/cancel")
async def cancel_waiting_updates(request_id: UUID, request: Request, user=Depends(administrator)):
    if request.url.scheme != "https":
        raise DomainError("https_required", "Use HTTPS to change an update queue", 403)
    return result(await services(request).update_queue.cancel_waiting(request_id))


@router.get("/updates/queue")
async def update_queue_status(request: Request, user=Depends(authenticated)):
    return result(services(request).update_queue.status())


@router.get("/notifications")
async def notifications(request: Request, user=Depends(authenticated)):
    return result({"entries": services(request).events.notifications(limit=25)})


@router.post("/notifications/{notification_id}/read")
async def read_notification(notification_id: str, request: Request, user=Depends(authenticated)):
    if not services(request).events.read_notification(notification_id):
        raise DomainError("notification_not_found", "Notification not found", 404)
    return result({"read": True})


@router.get("/updates/platform/credentials")
async def platform_update_credentials(request: Request, user=Depends(administrator)):
    return result(services(request).release_credentials.status())


@router.put("/updates/platform/credentials")
async def save_platform_update_credentials(
    body: GitHubTokenRequest, request: Request, user=Depends(administrator)
):
    configured = services(request).release_credentials.save(body.token)
    services(request).events.record(
        "updates.credentials.changed", "core", "Private release access was replaced"
    )
    return result(configured)


@router.delete("/updates/platform/credentials")
async def remove_platform_update_credentials(request: Request, user=Depends(administrator)):
    configured = services(request).release_credentials.remove()
    services(request).events.record(
        "updates.credentials.removed", "core", "Private release access was removed"
    )
    return result(configured)


@router.put("/settings")
async def save_settings(body: PlatformSettings, request: Request, user=Depends(authenticated)):
    svc = services(request)
    saved = svc.settings.save(body)
    svc.events.record("settings.updated", "core", "Platform settings updated")
    return result(saved.model_dump())


@router.get("/logs")
async def logs(request: Request, user=Depends(authenticated)):
    from datetime import UTC, datetime

    svc = services(request)
    entries = list(recent_logs)[-100:]
    for component, reader in (
        ("agent", lambda: svc.agent.request("GET", "/v1/diagnostics/logs")),
        ("mediavpn", lambda: svc.vpn_gateway.vpn(diagnostics=True)),
    ):
        try:
            payload = await reader()
            for entry in payload.get("entries", []):
                entries.append(
                    {
                        "timestamp": datetime.fromtimestamp(entry["timestamp"], UTC).isoformat(),
                        "level": entry["severity"].upper(),
                        "component": entry["type"],
                        "message": entry["message"],
                    }
                )
        except (DomainError, KeyError, TypeError, ValueError):
            entries.append(
                {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "level": "WARNING",
                    "component": component,
                    "message": "Persistent lifecycle diagnostics unavailable from this component; update or check its connection.",
                }
            )
    return result(sorted(entries, key=lambda entry: entry["timestamp"])[-400:])


@router.get("/events/stream")
async def stream(request: Request, user=Depends(authenticated), initial_health: bool = True):
    svc = services(request)
    token = request.cookies.get(COOKIE)
    if len(svc.events.subscribers) >= 32:
        raise DomainError("stream_limit", "Too many live connections", 429)

    async def generate():
        queue = asyncio.Queue(maxsize=32)
        svc.events.subscribers.add(queue)
        try:
            yield "retry: 5000\n\n"
            yield svc.events.encode({"type": "system.status", "data": svc.snapshot})
            # A shell with an in-flight /apps request needs only future changes.
            for app in await _apps_with_health(svc) if initial_health else []:
                yield svc.events.encode(
                    {
                        "type": "app.health.changed",
                        "data": {"id": app["id"], "health": app["health"]},
                    }
                )
            while not svc.events.stopping and not await request.is_disconnected():
                try:
                    svc.auth.authenticate(token)
                except DomainError:
                    yield "event: session.expired\ndata: {}\n\n"
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=svc.config.sample_seconds)
                    if svc.events.stopping:
                        break
                    yield svc.events.encode(event)
                except TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            svc.events.subscribers.discard(queue)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )
