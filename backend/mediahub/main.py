import asyncio
import contextlib
import logging
import os
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from starlette.exceptions import HTTPException
from starlette.middleware.cors import CORSMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from mediahub import __version__
from mediahub.agent_client import AgentClient
from mediahub.agent_updates import AgentUpdates
from mediahub.agent_updates_api import router as agent_updates_router
from mediahub.api import router
from mediahub.app_packages import router as app_packages_router
from mediahub.app_resources import AppResources
from mediahub.app_settings import router as app_settings_router
from mediahub.apps.cloudflared import (
    register_cloudflared_app,
    should_register_cloudflared_app,
)
from mediahub.apps.framework import AppManager
from mediahub.apps.remote_registry import register_remote_apps
from mediahub.apps.windows_share import register_windows_share_app
from mediahub.auth import AuthService
from mediahub.backups_api import router as backups_router
from mediahub.catalog import Catalog
from mediahub.cloudflare_management import CloudflareManagement, ConfiguredHostMiddleware
from mediahub.cloudflare_management import router as cloudflare_management_router
from mediahub.cloudflare_tunnel import CloudflareTunnelMonitor
from mediahub.config import Config
from mediahub.container_apps_api import router as container_apps_router
from mediahub.db import connect, migrate
from mediahub.errors import DomainError
from mediahub.events import EventBus
from mediahub.fjordhub_api import router as fjordhub_router
from mediahub.fjordhub_deploy import FjordHubDeploy
from mediahub.gpu_setup_api import router as gpu_setup_router
from mediahub.hosts import HostRegistry
from mediahub.hosts_api import router as hosts_router
from mediahub.imports import ImportPlanner
from mediahub.integrations.api import router as integrations_router
from mediahub.integrations.service import IntegrationService
from mediahub.library import router as library_router
from mediahub.logging import request_id, setup_logging
from mediahub.phase2_api import router as phase2_router
from mediahub.platform_update_runtime import PlatformUpdateRuntime
from mediahub.release_credentials import GitHubReleaseCredentials
from mediahub.resource_api import router as resource_router
from mediahub.security_api import router as security_router
from mediahub.seedbox_reachability import SeedboxReachability
from mediahub.seedbox_rss_feeds import RSSFeeds
from mediahub.settings import SettingsService
from mediahub.setup import SetupService
from mediahub.shared_vpn import SharedVPN
from mediahub.shared_vpn import router as shared_vpn_router
from mediahub.sso import router as sso_router
from mediahub.storage import StorageManager
from mediahub.storage_control import router as storage_control_router
from mediahub.system import SystemService
from mediahub.update_monitor import UpdateMonitor
from mediahub.update_queue import UpdateQueue
from mediahub.vpn_gateway import VPNGateway
from mediahub.vpn_gateway import router as vpn_gateway_router
from mediahub.vpn_incident import TorrentConnectionMonitor
from mediahub.windows_share import WindowsShareService
from mediahub.windows_share_api import router as windows_share_router

logger = logging.getLogger("mediahub.core")


# Vite's immutable filenames contain an eight-character content hash. Never cache
# an HTML fallback, API response or unversioned public file as an immutable asset.
VERSIONED_ASSET = re.compile(
    r"assets/[A-Za-z0-9._-]+-[a-zA-Z0-9_-]{8}\.(?:js|css|woff2?|svg|webp|png|jpg|avif)"
)


def accepts_gzip(header: str) -> bool:
    quality = {}
    for part in header.lower().split(","):
        coding, *params = part.strip().split(";")
        weight = 1.0
        for param in params:
            key, _, value = param.strip().partition("=")
            if key.strip() == "q":
                try:
                    weight = float(value)
                except ValueError:
                    weight = 0
        quality[coding.strip()] = 0 < weight <= 1
    return quality.get("gzip", quality.get("*", False))


def create_app(config: Config | None = None) -> FastAPI:
    config = config or Config()
    if not config.dev_mode:
        from mediahub.runtime_security import protect_process_memory

        protect_process_memory()
    setup_logging(config.log_level)

    @asynccontextmanager
    async def services_lifespan(app):
        config.data_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            config.data_dir.chmod(0o700)
        migrate(config.database_url)
        engine, sessions = connect(config.database_url)
        events = EventBus(sessions)
        svc = SimpleNamespace(
            config=config,
            engine=engine,
            sessions=sessions,
            events=events,
            system=SystemService(config),
            settings=SettingsService(sessions),
        )
        svc.auth = AuthService(sessions, config, events)
        svc.storage = StorageManager(sessions, config, events)
        svc.apps = AppManager(sessions, events, config)
        svc.apps.initialize()
        svc.agent = getattr(app.state, "local_runtime", None) or AgentClient(config)
        svc.catalog = Catalog(config, sessions, svc.agent)
        svc.windows_share = WindowsShareService(sessions)
        svc.integrations = IntegrationService(config, sessions, events)
        svc.release_credentials = GitHubReleaseCredentials(config)
        svc.cloudflare_tunnel = CloudflareTunnelMonitor(
            config, sessions=sessions, token_provider=svc.release_credentials.token
        )
        svc.cloudflare_tunnel.configure(svc.catalog.configuration("org.mediahub.cloudflared"))
        svc.platform_update = PlatformUpdateRuntime(svc)
        svc.hosts = HostRegistry(svc)
        svc.agent_updates = AgentUpdates(svc)
        svc.seedbox_reachability = SeedboxReachability(svc)
        svc.rss_feeds = RSSFeeds(svc)
        svc.fjordhub_deploy = FjordHubDeploy(sessions, svc.integrations)
        from mediahub.managed_apps import ManagedApps

        svc.managed_apps = ManagedApps(svc)
        await svc.managed_apps.initialize()
        from mediahub.managed_install import ManagedInstaller

        svc.managed_installer = ManagedInstaller(svc)
        await svc.managed_installer.initialize()
        svc.cloudflare_management = CloudflareManagement(svc)
        svc.shared_vpn = SharedVPN(svc)
        svc.torrent_connection = TorrentConnectionMonitor(svc)
        from mediahub.app_removal import reconcile_removed_settings

        reconcile_removed_settings(svc)
        svc.vpn_gateway = VPNGateway(svc)
        from mediahub.apps.plex_gpu import discover as discover_plex_gpu

        await discover_plex_gpu(svc)
        register_remote_apps(svc)
        from mediahub.app_dependencies import AppDependencies

        svc.app_dependencies = AppDependencies(svc)
        svc.app_dependencies.start()
        register_windows_share_app(svc)
        if should_register_cloudflared_app(svc):
            register_cloudflared_app(svc)
        from mediahub.package_catalog import PackageCatalog

        svc.package_catalog = PackageCatalog(config.data_dir)
        svc.updates = UpdateMonitor(svc)
        svc.update_queue = UpdateQueue(svc)
        svc.resources = AppResources(svc)
        svc.imports = ImportPlanner(sessions, svc.agent, svc.apps)
        await svc.system.refresh_host_capacity(svc.managed_apps.docker)
        svc.snapshot = svc.system.status()
        app.state.services = svc
        svc.setup = SetupService(svc)
        events.record(
            "system.started", "core", "MediaHub Core started; host status collected separately"
        )
        logger.info("Core started; host status collected separately")

        async def collect():
            while True:
                await asyncio.sleep(config.sample_seconds)
                try:
                    await svc.system.refresh_host_capacity(svc.managed_apps.docker)
                    svc.snapshot = svc.system.status()
                    events.publish("system.status", svc.snapshot)
                except Exception:
                    logger.error("System metrics temporarily unavailable")

        collector = asyncio.create_task(collect())

        async def collect_hosts():
            while True:
                try:
                    await svc.hosts.refresh()
                except Exception:
                    logger.error("Host status temporarily unavailable")
                await asyncio.sleep(15)

        resource_collector = asyncio.create_task(svc.resources.poll())
        host_collector = asyncio.create_task(collect_hosts())
        integration_collector = asyncio.create_task(svc.integrations.poll())
        update_collector = asyncio.create_task(svc.updates.poll())
        port_collector = asyncio.create_task(svc.seedbox_reachability.poll())
        rss_collector = asyncio.create_task(svc.rss_feeds.poll())
        cloudflare_collector = asyncio.create_task(svc.cloudflare_management.poll())
        vpn_gateway_collector = asyncio.create_task(svc.vpn_gateway.poll())
        torrent_collector = asyncio.create_task(svc.torrent_connection.poll())
        svc.update_queue.resume()
        try:
            yield
        finally:
            resource_collector.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await resource_collector
            if svc.app_dependencies.task:
                svc.app_dependencies.task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await svc.app_dependencies.task
            cloudflare_collector.cancel()
            vpn_gateway_collector.cancel()
            torrent_collector.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await torrent_collector
            with contextlib.suppress(asyncio.CancelledError):
                await vpn_gateway_collector
            await svc.vpn_gateway.close()
            with contextlib.suppress(asyncio.CancelledError):
                await cloudflare_collector
            await svc.cloudflare_management.close()
            await svc.managed_apps.close()
            await svc.update_queue.stop()
            port_collector.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await port_collector
            collector.cancel()
            host_collector.cancel()
            integration_collector.cancel()
            update_collector.cancel()
            rss_collector.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await rss_collector
            with contextlib.suppress(asyncio.CancelledError):
                await update_collector
            with contextlib.suppress(asyncio.CancelledError):
                await integration_collector
            with contextlib.suppress(asyncio.CancelledError):
                await host_collector
            with contextlib.suppress(asyncio.CancelledError):
                await collector
            engine.dispose()

    @asynccontextmanager
    async def lifespan(app):
        if config.runtime_mode == "external":
            async with services_lifespan(app):
                yield
            return
        from agent.main import AgentConfig, create_agent

        runtime_config = AgentConfig()
        local_app = create_agent(runtime_config)
        token = runtime_config.token_file.read_text().strip()
        app.state.local_runtime = AgentClient(config, token=token, local_app=local_app)
        async with local_app.router.lifespan_context(local_app):
            async with services_lifespan(app):
                yield

    app = FastAPI(
        title="MediaHub API",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(ConfiguredHostMiddleware, config=config)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=sorted(config.origins),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Content-Type", "X-MediaHub-CSRF"],
    )

    def failure(code, message, status, rid=None):
        return JSONResponse(
            {
                "data": None,
                "error": {"code": code, "message": message},
                "metadata": {"requestId": rid or request_id.get(), "version": __version__},
            },
            status_code=status,
        )

    @app.middleware("http")
    async def security(request: Request, call_next):
        rid = str(uuid4())
        token = request_id.set(rid)
        try:
            origin = request.headers.get("origin")
            if (
                config.base_url.startswith("https://")
                and request.url.scheme != "https"
                and request.url.path.startswith("/api/")
                and request.url.path not in {"/api/v1/health", "/api/health"}
            ):
                # Reject before parsing credentials. Never redirect a sensitive POST.
                # ProxyHeadersMiddleware already validates the trusted proxy boundary.
                response = failure("https_required", "Use the configured HTTPS address", 403, rid)
            elif (
                request.method not in {"GET", "HEAD", "OPTIONS"}
                and origin
                and origin not in config.origins
            ):
                response = failure("origin_rejected", "Request origin is not allowed", 403, rid)
            else:
                try:
                    response = await call_next(request)
                except Exception:
                    logger.error("Request failed; internal details withheld")
                    response = failure(
                        "internal_error", "Service temporarily unavailable", 500, rid
                    )
            response.headers["X-Request-ID"] = rid
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Frame-Options"] = "DENY"
            if request.url.path.startswith(
                "/api/"
            ) and "text/event-stream" not in response.headers.get("content-type", ""):
                response.headers["Cache-Control"] = "no-store"
            return response
        finally:
            request_id.reset(token)

    @app.exception_handler(DomainError)
    async def domain_error(request, error):
        return failure(error.code, error.message, error.status)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        # No input values: even validation failures must not echo passwords.
        fields = sorted({".".join(map(str, item["loc"])) for item in error.errors()})
        return failure("invalid_request", "Check these fields: " + ", ".join(fields), 422)

    @app.exception_handler(HTTPException)
    async def http_error(request, error):
        return failure(
            "http_error",
            "Resource not found" if error.status_code == 404 else "Request rejected",
            error.status_code,
        )

    app.include_router(router, prefix="/api/v1")
    app.include_router(resource_router, prefix="/api/v1")
    app.include_router(resource_router, prefix="/api")
    app.include_router(app_settings_router, prefix="/api/v1")
    from mediahub.managed_install import router as managed_install_router

    app.include_router(managed_install_router, prefix="/api/v1")
    app.include_router(sso_router, prefix="/api/v1")
    app.include_router(library_router, prefix="/api/v1")
    app.include_router(cloudflare_management_router, prefix="/api/v1")
    app.include_router(shared_vpn_router, prefix="/api/v1")
    app.include_router(vpn_gateway_router, prefix="/api/v1")
    app.include_router(phase2_router, prefix="/api/v1")
    app.include_router(container_apps_router, prefix="/api/v1")
    app.include_router(gpu_setup_router, prefix="/api/v1")
    app.include_router(app_packages_router, prefix="/api/v1")
    app.include_router(storage_control_router, prefix="/api/v1")
    app.include_router(hosts_router, prefix="/api/v1")
    app.include_router(agent_updates_router, prefix="/api/v1")
    app.include_router(fjordhub_router, prefix="/api/v1")
    app.include_router(integrations_router, prefix="/api/v1")
    app.include_router(security_router, prefix="/api/v1")
    app.include_router(backups_router, prefix="/api/v1")
    app.include_router(windows_share_router, prefix="/api/v1")
    app.include_router(router, prefix="/api", include_in_schema=False)

    @app.get("/{path:path}", include_in_schema=False)
    async def frontend(path: str, request: Request):
        if path.startswith("api/"):
            raise DomainError("not_found", "API endpoint not found", 404)
        root = config.frontend_dir.resolve()
        target = (root / path).resolve()
        if not target.is_relative_to(root):
            raise DomainError("not_found", "Resource not found", 404)
        if target.is_file():
            if VERSIONED_ASSET.fullmatch(path):
                headers = {
                    "Cache-Control": "public, max-age=31536000, immutable",
                    "Vary": "Accept-Encoding",
                }
                compressed = target.with_name(target.name + ".gz")
                if (
                    "range" not in request.headers
                    and accepts_gzip(request.headers.get("accept-encoding", ""))
                    and compressed.is_file()
                    and not compressed.is_symlink()
                    and target.suffix in {".js", ".css"}
                ):
                    headers["Content-Encoding"] = "gzip"
                    mime = "text/css" if target.suffix == ".css" else "text/javascript"
                    return FileResponse(compressed, media_type=mime, headers=headers)
                return FileResponse(target, headers=headers)
            return FileResponse(target, headers={"Cache-Control": "no-cache"})
        if path.startswith("assets/"):
            raise DomainError("not_found", "Asset not found", 404)
        if (root / "index.html").is_file():
            return FileResponse(root / "index.html", headers={"Cache-Control": "no-cache"})
        return failure(
            "frontend_not_built", "Build the frontend or open the Vite development server", 503
        )

    # Keep proxy trust at one layer, including in tests/alternate ASGI deployments.
    # Untrusted direct clients cannot spoof scheme or client IP using forwarded headers.
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=config.trusted_proxies)
    return app
