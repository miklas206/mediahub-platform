"""Opt-in Cloudflare API management and app-bound origin reconciliation."""

import asyncio
import contextlib
import copy
import re
import time
from ipaddress import ip_address
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from pydantic import Field, SecretStr
from sqlalchemy import select
from starlette.middleware.trustedhost import TrustedHostMiddleware

from mediahub import cloudflare_vpn_dns
from mediahub.api import administrator, result, services
from mediahub.apps.containers import CONTAINER_APPS
from mediahub.contracts import StrictModel
from mediahub.db import InstalledApp, Setting
from mediahub.errors import DomainError
from mediahub.secret_store import SecretStore

KEY = "cloudflare-management"
API = "https://api.cloudflare.com/client/v4"
APPS = {
    "mediahub": "MediaHub",
    "org.mediahub.mediaseed": "MediaSeed",
    "org.mediahub.mediavpn": "MediaVPN",
    "org.mediahub.plex": "Plex",
    "org.mediahub.jellyfin": "Jellyfin",
    **{"org.mediahub." + app: config["name"] for app, config in CONTAINER_APPS.items()},
}


def secure_administrator(request: Request, user=Depends(administrator)):
    if request.url.scheme != "https" and not services(request).config.dev_mode:
        raise DomainError(
            "https_required", "Use HTTPS to manage Cloudflare credentials and routes", 400
        )
    return user


router = APIRouter(prefix="/cloudflare/manage", dependencies=[Depends(secure_administrator)])


def hostname(value):
    try:
        name = value.strip().rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise DomainError("invalid_hostname", "Use a valid public hostname", 422) from None
    if (
        len(name) > 253
        or "." not in name
        or any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
            for part in name.split(".")
        )
    ):
        raise DomainError("invalid_hostname", "Use a valid public hostname", 422)
    return name


class Credentials(StrictModel):
    accountId: str = Field(pattern=r"^[a-fA-F0-9]{32}$")
    token: SecretStr = Field(min_length=20, max_length=512)


class NewTunnel(StrictModel):
    name: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9 _.-]*$")


class PublishApp(StrictModel):
    zoneId: str = Field(pattern=r"^[a-fA-F0-9]{32}$")
    label: str = Field(min_length=1, max_length=100)
    packageId: str = Field(max_length=120)


class RouteInput(StrictModel):
    tunnelId: UUID
    zoneId: str = Field(pattern=r"^[a-fA-F0-9]{32}$")
    hostname: str = Field(min_length=3, max_length=253)
    packageId: str = Field(max_length=120)
    autoSync: bool = True
    caPool: str = Field(
        default="/etc/cloudflared/mediahub-ca.pem", max_length=300, pattern=r"^/[A-Za-z0-9_/.-]+$"
    )


class RouteMode(StrictModel):
    autoSync: bool


class DiscoveredRoute(StrictModel):
    tunnelId: UUID
    zoneId: str = Field(pattern=r"^[a-fA-F0-9]{32}$")
    packageId: str = Field(max_length=120)
    recordId: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{32}$")


class DNSRecord(StrictModel):
    zoneId: str = Field(pattern=r"^[a-fA-F0-9]{32}$")
    hostname: str = Field(min_length=3, max_length=253)
    type: Literal["A", "AAAA", "CNAME"]
    content: str = Field(min_length=1, max_length=253)
    proxied: bool = False


class ConfiguredHostMiddleware(TrustedHostMiddleware):
    """Keep exact approved hosts current when an administrator publishes the hub."""

    def __init__(self, app, config):
        self.config = config
        super().__init__(
            app, allowed_hosts=sorted({urlsplit(origin).hostname for origin in config.origins})
        )

    async def __call__(self, scope, receive, send):
        self.allowed_hosts = sorted({urlsplit(origin).hostname for origin in self.config.origins})
        await super().__call__(scope, receive, send)


class CloudflareManagement:
    def __init__(self, svc):
        self.svc = svc
        self.lock = asyncio.Lock()
        self.setup_lock = asyncio.Lock()
        self.setup_task = None
        self.store = SecretStore((svc.config.data_dir / "cloudflare-secrets").resolve())
        self.retry_at = 0.0
        self.discovery_at = 0.0
        state = self.state()
        if state.get("setup", {}).get("state") == "running":
            state["setup"].update(
                state="failed",
                code="setup_interrupted",
                message="Setup was interrupted. Retry to continue the saved configuration.",
            )
            self.save(state)
        self.monitor_routes(self.state())
        for route in self.state()["routes"]:
            if route["packageId"] == "mediahub" and route.get("lastApplied"):
                self.allow_hub_origin(route["hostname"])

    def monitor_routes(self, state):
        monitor = self.svc.cloudflare_tunnel
        urls = ["https://" + row["hostname"] for row in state["routes"] if row.get("lastApplied")]
        if any(url not in monitor.probe_urls for url in urls):
            monitor.probe_urls = list(dict.fromkeys([*monitor.probe_urls, *urls]))
            monitor.cached = None

    def allow_hub_origin(self, name):
        origin = "https://" + hostname(name)
        if origin not in self.svc.config.allowed_origins:
            self.svc.config.allowed_origins.append(origin)

    def state(self):
        with self.svc.sessions() as db:
            row = db.scalar(select(Setting).where(Setting.key == KEY))
            return (
                copy.deepcopy(row.value) if row else {"accountId": "", "tunnels": [], "routes": []}
            )

    def save(self, value):
        with self.svc.sessions.begin() as db:
            row = db.scalar(select(Setting).where(Setting.key == KEY))
            if row:
                row.value = copy.deepcopy(value)
            else:
                db.add(Setting(key=KEY, value=copy.deepcopy(value)))

    def configured(self):
        return self.store.status("api_token")["configured"]

    async def call(self, method, path, body=None, params=None, token=None):
        if time.monotonic() < self.retry_at:
            raise DomainError(
                "cloudflare_backoff",
                "Cloudflare request limit reached; waiting before retrying",
                429,
            )
        if token is None:
            if not self.configured():
                raise DomainError(
                    "cloudflare_credentials", "Connect your Cloudflare account first", 409
                )
            token = self.store.get("api_token").decode()
        try:
            async with httpx.AsyncClient(
                timeout=20, trust_env=False, follow_redirects=False
            ) as client:
                response = await client.request(
                    method,
                    API + path,
                    params=params,
                    json=body,
                    headers={"Authorization": "Bearer " + token},
                )
            if response.status_code == 429:
                raw = response.headers.get("Retry-After", "60")
                self.retry_at = time.monotonic() + min(
                    3600, max(60, int(raw) if raw.isdigit() else 60)
                )
                raise DomainError(
                    "cloudflare_backoff",
                    "Cloudflare request limit reached; waiting before retrying",
                    429,
                )
            if response.status_code in {401, 403}:
                permission = (
                    "Zone > DNS > " + ("Read or Edit" if method == "GET" else "Edit")
                    if "/dns_records" in path
                    else "Account > Cloudflare Tunnel > "
                    + (
                        "Read or Edit"
                        if method == "GET" and not path.endswith("/token")
                        else "Edit"
                    )
                    if "/cfd_tunnel" in path
                    else "Zone > Zone > Read"
                )
                raise DomainError(
                    "cloudflare_permissions",
                    "Cloudflare rejected this request. Check the token, account/zone scope and permission: "
                    + permission,
                    409,
                )
            response.raise_for_status()
            envelope = response.json()
            if not envelope.get("success"):
                raise ValueError()
            return envelope["result"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise DomainError(
                "cloudflare_api",
                "Cloudflare request failed; saved configuration was preserved",
                502,
            ) from None

    async def credentials(self, body):
        if self.setup_task and not self.setup_task.done():
            raise DomainError("setup_running", "Wait for domain setup to finish", 409)
        async with self.lock:
            if self.setup_task and not self.setup_task.done():
                raise DomainError("setup_running", "Wait for domain setup to finish", 409)
            state = self.state()
            if (
                state["accountId"]
                and state["accountId"] != body.accountId
                and (state["tunnels"] or state.get("automaticTunnel"))
            ):
                raise DomainError(
                    "cloudflare_account", "Use the account that owns the saved tunnels", 409
                )
            token = body.token.get_secret_value().strip()
            await self.call(
                "GET",
                "/zones",
                params={"account.id": body.accountId, "per_page": 1},
                token=token,
            )
            if self.configured():
                self.store.replace("api_token", token.encode())
            else:
                self.store.put("api_token", token.encode())
            if state["accountId"] != body.accountId:
                state.pop("discovery", None)
            state["accountId"] = body.accountId
            self.save(state)
            self.discovery_at = 0.0
            await self.discover_locked()
            await cloudflare_vpn_dns.refresh_profiles(self, force=True)
            return self.public()

    async def pages(self, path, params=None, per_page=50):
        """Fetch complete lists; fail explicitly rather than silently truncating them."""
        rows = []
        for page in range(1, 101):
            batch = await self.call(
                "GET", path, params={**(params or {}), "page": page, "per_page": per_page}
            )
            if not isinstance(batch, list):
                raise DomainError("cloudflare_api", "Cloudflare returned an invalid list", 502)
            rows.extend(batch)
            if len(batch) < per_page:
                return rows
        raise DomainError(
            "cloudflare_list_limit", "Too many Cloudflare results; narrow the token scope", 409
        )

    async def discover(self, force=False):
        # Image pulls and upstream requests run in the setup task. Progress polling
        # must remain responsive while that task holds the mutation lock.
        if self.setup_task and not self.setup_task.done():
            return self.public()
        async with self.lock:
            from mediahub.cloudflare_connector import observe

            await observe(self)
            if self.configured():
                await cloudflare_vpn_dns.refresh_profiles(self, force=force)
            now = time.monotonic()
            # Explicit refresh can bypass the five-minute cache, at most once per 30 seconds.
            if self.configured() and (
                now >= self.discovery_at or (force and now >= self.discovery_at - 270)
            ):
                await self.discover_locked()
            return self.public()

    async def discover_locked(self):
        state = self.state()
        previous = state.get("discovery", {})
        discovery = {
            "zones": [],
            "records": [],
            "tunnels": [],
            "issues": [],
            "checkedAt": int(time.time()),
            "complete": True,
            "apps": [],
        }
        # Cache both successes and failures: UI polling never floods Cloudflare.
        self.discovery_at = time.monotonic() + 300

        async def fetch(key, path, params, permission, per_page=50):
            try:
                return await self.pages(path, params, per_page)
            except DomainError as error:
                discovery["complete"] = False
                discovery["issues"].append(
                    {
                        "resource": key,
                        "permission": permission,
                        "message": error.message,
                        "code": error.code,
                    }
                )
                return None

        zones = await fetch(
            "zones",
            "/zones",
            {"account.id": state["accountId"]},
            "Zone > Zone > Read (selected domains)",
        )
        if zones is None:
            discovery["zones"] = previous.get("zones", [])
            discovery["records"] = previous.get("records", [])
        else:
            for zone in zones:
                discovery["zones"].append({"id": zone["id"], "name": zone["name"]})
                records = await fetch(
                    zone["name"],
                    "/zones/" + zone["id"] + "/dns_records",
                    {},
                    "Zone > DNS > Read / Edit: " + zone["name"],
                    100,
                )
                if records is None:
                    discovery["records"].extend(
                        row for row in previous.get("records", []) if row["zoneId"] == zone["id"]
                    )
                else:
                    discovery["records"].extend(
                        {
                            "id": row["id"],
                            "zoneId": zone["id"],
                            "name": row["name"],
                            "type": row["type"],
                            "content": row.get("content", "")
                            if row["type"] in {"A", "AAAA", "CNAME"}
                            else "",
                            "proxied": row.get("proxied", False),
                        }
                        for row in records
                    )
        tunnels = await fetch(
            "tunnels",
            "/accounts/" + state["accountId"] + "/cfd_tunnel",
            {"is_deleted": "false"},
            "Account > Cloudflare Tunnel > Read",
        )
        discovery["tunnels"] = (
            previous.get("tunnels", [])
            if tunnels is None
            else [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "remote": row.get("config_src") == "cloudflare",
                    "connection": row.get("status")
                    if row.get("status") in ("healthy", "inactive", "down", "degraded")
                    else None,
                }
                for row in tunnels
            ]
        )
        for package, name in APPS.items():
            try:
                origin = await self.origin(package)
                discovery["apps"].append(
                    {"packageId": package, "name": name, "origin": origin, "message": ""}
                )
            except DomainError as error:
                discovery["apps"].append(
                    {"packageId": package, "name": name, "origin": None, "message": error.message}
                )
        state["discovery"] = discovery
        self.save(state)

    async def adopt(self, tunnel):
        async with self.lock:
            state = self.state()
            # Explicit selection only; merely discovering tunnels grants no management ownership.
            remote = await self.call(
                "GET", "/accounts/" + state["accountId"] + "/cfd_tunnel/" + tunnel
            )
            if remote.get("deleted_at") or remote.get("config_src") != "cloudflare":
                raise DomainError(
                    "tunnel_configuration", "Choose a remotely managed Cloudflare tunnel", 409
                )
            if not any(row["id"] == tunnel for row in state["tunnels"]):
                if len(state["tunnels"]) >= 8:
                    raise DomainError(
                        "tunnel_limit", "At most eight managed tunnels are supported", 409
                    )
                state["tunnels"].append({"id": str(UUID(remote["id"])), "name": remote["name"]})
                self.save(state)
            return self.public()

    async def bind_discovered(self, body):
        # Resolve IDs to authoritative names server-side, never accept an origin/IP from the browser.
        zone = await self.call("GET", "/zones/" + body.zoneId)
        if body.packageId not in APPS:
            raise DomainError("app_unknown", "Choose a supported MediaHub app", 422)
        if body.recordId:
            record = await self.call(
                "GET", "/zones/" + body.zoneId + "/dns_records/" + body.recordId
            )
            if (
                record["type"] != "CNAME"
                or not record.get("proxied")
                or record["content"].rstrip(".") != str(body.tunnelId) + ".cfargotunnel.com"
            ):
                raise DomainError(
                    "dns_conflict", "This record points elsewhere; it was not changed", 409
                )
            name = record["name"]
        else:
            label = {
                "mediahub": "mediahub",
                "org.mediahub.mediaseed": "seed",
                "org.mediahub.mediavpn": "vpn",
                "org.mediahub.plex": "plex",
                "org.mediahub.jellyfin": "jellyfin",
            }[body.packageId]
            name = label + "." + zone["name"]
        return await self.bind(
            RouteInput(
                tunnelId=body.tunnelId, zoneId=body.zoneId, hostname=name, packageId=body.packageId
            )
        )

    def public(self):
        with self.svc.sessions() as db:
            installed = set(
                db.scalars(
                    select(InstalledApp.package_id).where(
                        InstalledApp.is_mock.is_(False),
                        InstalledApp.state.not_in(
                            {"uninstalled", "removing", "installing", "failed"}
                        ),
                    )
                )
            )
        return {
            **self.state(),
            "configured": self.configured(),
            "vpn": getattr(self, "vpn_snapshot", {"profiles": [], "message": None}),
            "vpnRecords": self.state().get("vpnRecords", []),
            "apps": [
                {"packageId": key, "name": value}
                for key, value in APPS.items()
                if key == "mediahub" or key in installed
            ],
        }

    def prefix(self, state, tunnel):
        if not any(item["id"] == tunnel for item in state["tunnels"]):
            raise DomainError(
                "tunnel_not_owned", "Choose a tunnel created through this MediaHub", 409
            )
        return "/accounts/" + state["accountId"] + "/cfd_tunnel/" + tunnel

    def setup_progress(self, **values):
        state = self.state()
        state.setdefault("setup", {}).update(**values, checkedAt=int(time.time()))
        self.save(state)

    async def publish(self, body):
        """Start a serialized, resumable app-domain operation without an HTTP timeout."""
        async with self.setup_lock:
            current = self.state().get("setup", {})
            requested = body.model_dump()
            if self.setup_task and not self.setup_task.done():
                if all(current.get(key) == value for key, value in requested.items()):
                    return self.public()
                raise DomainError("setup_running", "Wait for domain setup to finish", 409)
            async with self.lock:
                if not self.configured() or not self.state()["accountId"]:
                    raise DomainError(
                        "cloudflare_credentials", "Connect your Cloudflare account first", 409
                    )
                # Reject malformed labels and unavailable apps before accepting the job.
                hostname(body.label + ".example.com")
                await self.origin(body.packageId)
                self.setup_progress(
                    **requested,
                    state="running",
                    phase="checking",
                    code=None,
                    hostname="",
                    message="Checking the app, domain and local connector requirements",
                )
                self.setup_task = asyncio.create_task(self.run_publish(body))
            return self.public()

    @staticmethod
    def validate_connector_origin(origin):
        parsed = urlsplit(origin)
        try:
            address = ip_address(parsed.hostname or "")
        except ValueError:
            address = None
        if not address or address.is_loopback:
            raise DomainError(
                "connector_origin",
                "Configure the app's private LAN address before publishing it",
                409,
            )

    async def run_publish(self, body):
        from mediahub.cloudflare_connector import install, preflight

        try:
            async with asyncio.timeout(300), self.lock:
                origin = await self.origin(body.packageId)
                state = self.state()
                zone = await self.call("GET", "/zones/" + body.zoneId)
                if zone.get("account", {}).get("id") != state["accountId"]:
                    raise DomainError(
                        "cloudflare_account",
                        "Choose a domain in the connected Cloudflare account",
                        409,
                    )
                name = hostname(body.label + "." + zone["name"])
                route = next((row for row in state["routes"] if row["hostname"] == name), None)
                if route and (
                    route["packageId"] != body.packageId or route["zoneId"] != body.zoneId
                ):
                    raise DomainError(
                        "route_exists", "This hostname is already linked to another app", 409
                    )
                if not route and len(state["routes"]) >= 32:
                    raise DomainError("route_exists", "The app domain limit was reached", 409)
                dedicated = state.get("automaticTunnel", {})
                manual_route = route and route["tunnelId"] != dedicated.get("id")
                if not manual_route:
                    self.validate_connector_origin(origin)
                    await preflight(self)
                records = await self.call(
                    "GET",
                    "/zones/" + body.zoneId + "/dns_records",
                    params={"name": name, "per_page": 100},
                )
                # Existing manual routes may be retried but their tunnel and connector
                # are never replaced or silently adopted by automatic setup.
                expected_tunnel = route["tunnelId"] if route else dedicated.get("id")
                if records and (
                    len(records) != 1
                    or not expected_tunnel
                    or records[0].get("type") != "CNAME"
                    or records[0].get("content", "").rstrip(".")
                    != expected_tunnel + ".cfargotunnel.com"
                    or not records[0].get("proxied")
                ):
                    raise DomainError(
                        "dns_conflict",
                        "An existing DNS record uses this hostname; it was not overwritten",
                        409,
                    )
                if not route and not dedicated.get("id") and len(state["tunnels"]) >= 8:
                    raise DomainError(
                        "tunnel_limit", "At most eight managed tunnels are supported", 409
                    )
                self.setup_progress(
                    hostname=name,
                    phase="tunnel",
                    message="Preparing MediaHub's connection to Cloudflare",
                )
                if manual_route:
                    tunnel = route["tunnelId"]
                    self.prefix(state, tunnel)
                else:
                    tunnel = await self.automatic_tunnel()
                if not manual_route:
                    self.setup_progress(
                        phase="connector",
                        message="Installing and starting the local Cloudflare connector",
                    )
                    connector = await install(self, tunnel)
                    state = self.state()
                    state.setdefault("connectors", {})[tunnel] = connector
                    self.save(state)
                self.setup_progress(
                    phase="publishing",
                    message="Connecting the domain to the app and saving its HTTPS address",
                )
                origin = await self.origin(body.packageId)
                if not manual_route:
                    self.validate_connector_origin(origin)
                state = self.state()
                route = next((row for row in state["routes"] if row["hostname"] == name), None)
                if not route:
                    from mediahub.app_settings import saved_address

                    route = {
                        "id": uuid4().hex,
                        "tunnelId": tunnel,
                        "zoneId": body.zoneId,
                        "hostname": name,
                        "packageId": body.packageId,
                        "autoSync": True,
                        "caPool": "/etc/cloudflared/mediahub-ca.pem",
                        "lastApplied": None,
                        "status": "pending",
                        "message": "Publishing app route",
                        "previousExternalUrl": saved_address(self.svc, body.packageId),
                    }
                    state["routes"].append(route)
                    self.save(state)
                await self.reconcile_route(state, route, origin)
                self.save(state)
                self.monitor_routes(state)
                if route["status"] != "synced":
                    raise DomainError("route_publish_failed", route["message"], 409)
                self.discovery_at = 0
                self.setup_progress(
                    state="succeeded",
                    phase="configured",
                    code=None,
                    connectorMode="existing" if manual_route else "local",
                    message=(
                        "Domain configured using its existing connector. Check that connection separately."
                        if manual_route
                        else "Domain configured. The connector may need a moment to connect."
                    ),
                )
        except asyncio.CancelledError:
            self.setup_progress(
                state="failed",
                code="setup_interrupted",
                message="Setup was interrupted. Retry to continue the saved configuration.",
            )
            raise
        except DomainError as error:
            self.setup_progress(state="failed", code=error.code, message=error.message)
        except Exception:
            # Docker and API exception bodies can contain credential-bearing requests.
            self.setup_progress(
                state="failed",
                code="setup_failed",
                message="Domain setup could not finish. Saved progress was preserved; retry to continue.",
            )

    async def automatic_tunnel(self):
        """Recover only our durably recorded random name after a lost POST response."""
        state = self.state()
        dedicated = state.get("automaticTunnel")
        if not dedicated:
            dedicated = {"name": "mediahub-" + uuid4().hex, "accountId": state["accountId"]}
            state["automaticTunnel"] = dedicated
            self.save(state)
        if dedicated["accountId"] != state["accountId"]:
            raise DomainError(
                "cloudflare_account", "The automatic tunnel belongs to another account", 409
            )
        prefix = "/accounts/" + state["accountId"] + "/cfd_tunnel"
        if dedicated.get("id"):
            remote = await self.call("GET", prefix + "/" + dedicated["id"])
        else:
            rows = await self.pages(prefix, {"name": dedicated["name"], "is_deleted": "false"})
            matches = [row for row in rows if row.get("name") == dedicated["name"]]
            if len(matches) > 1:
                raise DomainError(
                    "tunnel_conflict", "Multiple tunnels match the saved setup identity", 409
                )
            remote = (
                matches[0]
                if matches
                else await self.call(
                    "POST",
                    prefix,
                    {"name": dedicated["name"], "config_src": "cloudflare"},
                )
            )
        if (
            remote.get("deleted_at")
            or remote.get("config_src") != "cloudflare"
            or remote.get("name") != dedicated["name"]
        ):
            raise DomainError("tunnel_conflict", "The saved automatic tunnel identity changed", 409)
        tunnel = str(UUID(remote["id"]))
        if dedicated.get("id") and dedicated["id"] != tunnel:
            raise DomainError("tunnel_conflict", "The saved automatic tunnel identity changed", 409)
        dedicated["id"] = tunnel
        if not any(row["id"] == tunnel for row in state["tunnels"]):
            state["tunnels"].append({"id": tunnel, "name": dedicated["name"]})
        self.save(state)
        from mediahub.apps.cloudflared import register_cloudflared_app

        register_cloudflared_app(self.svc)
        return tunnel

    async def close(self):
        if self.setup_task and not self.setup_task.done():
            self.setup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.setup_task

    async def create(self, name):
        async with self.lock:
            state = self.state()
            if len(state["tunnels"]) >= 8:
                raise DomainError(
                    "tunnel_limit", "At most eight managed tunnels are supported", 409
                )
            if any(item["name"] == name for item in state["tunnels"]):
                raise DomainError("tunnel_exists", "A tunnel with this name is already saved", 409)
            remote = await self.call(
                "POST",
                "/accounts/" + state["accountId"] + "/cfd_tunnel",
                {"name": name, "config_src": "cloudflare"},
            )
            tunnel = {"id": str(UUID(remote["id"])), "name": name}
            state["tunnels"].append(tunnel)
            self.save(state)
            from mediahub.apps.cloudflared import register_cloudflared_app

            register_cloudflared_app(self.svc)
            self.svc.events.record(
                "cloudflare.tunnel_created",
                tunnel["id"],
                "Cloudflare tunnel created; connector required",
            )
            return self.public()

    async def dns_record(self, body):
        async with self.lock:
            name = hostname(body.hostname)
            zone = await self.call("GET", "/zones/" + body.zoneId)
            if name != zone["name"] and not name.endswith("." + zone["name"]):
                raise DomainError(
                    "wrong_zone", "The hostname does not belong to the selected DNS zone", 422
                )
            if body.type == "CNAME":
                content = hostname(body.content)
                if content == name:
                    raise DomainError("dns_loop", "A CNAME cannot point to itself", 422)
            else:
                try:
                    address = ip_address(body.content)
                    if address.version != (4 if body.type == "A" else 6):
                        raise ValueError()
                    content = str(address)
                except ValueError:
                    raise DomainError(
                        "dns_address", "Choose an IP address matching the record type", 422
                    ) from None
            prefix = "/zones/" + body.zoneId + "/dns_records"
            existing = await self.call("GET", prefix, params={"name": name, "per_page": 100})
            values = {"type": body.type, "content": content, "proxied": body.proxied}
            if existing:
                if len(existing) == 1 and all(
                    existing[0].get(key) == value for key, value in values.items()
                ):
                    return self.public()
                raise DomainError(
                    "dns_conflict",
                    "This hostname already has DNS records; review them before replacing anything",
                    409,
                )
            remote = await self.call(
                "POST", prefix, {"name": name, **values, "ttl": 1, "comment": "Created by MediaHub"}
            )
            state = self.state()
            state.setdefault("dnsRecords", []).append(
                {"id": remote["id"], "zoneId": body.zoneId, "hostname": name, **values}
            )
            self.save(state)
            return self.public()

    async def origin(self, package):
        if package not in APPS:
            raise DomainError("unsupported_app", "Choose a supported MediaHub app", 422)
        if package not in {row["packageId"] for row in self.public()["apps"]}:
            raise DomainError("app_unavailable", "The linked app is not installed", 409)
        if package == "mediahub":
            address = self.svc.config.base_url
        elif package == "org.mediahub.plex" or package in {
            "org.mediahub." + app for app in CONTAINER_APPS
        }:
            app = package.rsplit(".", 1)[-1]
            key = "plex_installation" if app == "plex" else "container_installation_" + app
            with self.svc.sessions() as db:
                binding = db.scalar(select(Setting).where(Setting.key == key))
                if not binding:
                    raise DomainError(
                        "app_unavailable", "Install the app on a paired MediaHub host first", 409
                    )
                host = binding.value["hostId"]
            client = self.svc.hosts.client(host)
            report = await client.request(
                "GET",
                "/v1/plex/status" if app == "plex" else "/v1/container-apps/" + app + "/status",
            )
            if report.get("state") != "running":
                raise DomainError(
                    "app_unavailable", "The linked app is not running; route was preserved", 409
                )
            address = report.get("url")
        else:
            with self.svc.sessions() as db:
                app = db.scalar(select(InstalledApp).where(InstalledApp.package_id == package))
                if not app or app.is_mock or app.state in {"uninstalled", "removing"}:
                    raise DomainError("app_unavailable", "The linked app is not installed", 409)
            address = self.svc.config.sso_app_urls.get(
                package
            ) or self.svc.config.operator_app_urls.get(package)
            if package in self.svc.managed_apps.policy:
                rows = await self.svc.managed_apps.containers(package)
                service, port = (
                    ("sso-proxy", "443/tcp")
                    if package.endswith("mediavpn")
                    else ("app", "18800/tcp")
                )
                row = next(
                    (
                        item
                        for item in rows
                        if item["Config"]["Labels"].get("com.docker.compose.service") == service
                    ),
                    None,
                )
                if row is None or not row["State"].get("Running"):
                    raise DomainError(
                        "app_unavailable", "The linked app is not running; route was preserved", 409
                    )
                actual = await self.svc.managed_apps.docker(
                    "GET", "/containers/" + row["Id"] + "/json"
                )
                bindings = actual.get("NetworkSettings", {}).get("Ports", {}).get(port) or []
                if not bindings:
                    raise DomainError(
                        "app_unavailable", "The app has no published local web port", 409
                    )
                binding = next(
                    (item for item in bindings if ":" not in item["HostIp"]), bindings[0]
                )
                host = binding["HostIp"]
                if host in {"", "0.0.0.0", "::"}:
                    host = urlsplit(self.svc.config.base_url).hostname
                host = "[" + host + "]" if ":" in host else host
                address = "https://" + host + ":" + binding["HostPort"]
        parsed = urlsplit(address or "")
        try:
            ip = ip_address(parsed.hostname or "")
            valid = ip.is_private and not (ip.is_unspecified or ip.is_multicast or ip.is_link_local)
            _ = parsed.port
        except ValueError:
            valid = parsed.hostname in {"localhost", "core", "agent"}
        if (
            not valid
            or parsed.scheme not in {"http", "https"}
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise DomainError("app_origin", "The app needs a valid local HTTP(S) address", 409)
        return address.rstrip("/")

    async def bind(self, body):
        async with self.lock:
            state = self.state()
            tunnel = str(body.tunnelId)
            self.prefix(state, tunnel)
            name = hostname(body.hostname)
            if len(state["routes"]) >= 32 or any(
                item["hostname"] == name for item in state["routes"]
            ):
                raise DomainError(
                    "route_exists",
                    "This hostname is already linked or the route limit was reached",
                    409,
                )
            zone = await self.call("GET", "/zones/" + body.zoneId)
            if name != zone["name"] and not name.endswith("." + zone["name"]):
                raise DomainError(
                    "wrong_zone", "The hostname does not belong to the selected DNS zone", 422
                )
            origin = await self.origin(body.packageId)
            from mediahub.app_settings import saved_address

            route = {
                "id": uuid4().hex,
                "tunnelId": tunnel,
                "zoneId": body.zoneId,
                "hostname": name,
                "packageId": body.packageId,
                "autoSync": body.autoSync,
                "caPool": body.caPool,
                "lastApplied": None,
                "status": "pending",
                "message": "Publishing app route",
                "previousExternalUrl": saved_address(self.svc, body.packageId),
            }
            # Persist before remote writes so partial DNS/config success can be retried.
            state["routes"].append(route)
            self.save(state)
            await self.reconcile_route(state, route, origin)
            self.save(state)
            self.monitor_routes(state)
            return self.public()

    async def reconcile_route(self, state, route, origin):
        try:
            prefix = self.prefix(state, route["tunnelId"])
            remote = await self.call("GET", prefix + "/configurations")
            config = copy.deepcopy(
                remote.get("config") or {"ingress": [{"service": "http_status:404"}]}
            )
            ingress = config.get("ingress") or [{"service": "http_status:404"}]
            config["ingress"] = ingress
            matches = [
                item for item in ingress if item.get("hostname", "").lower() == route["hostname"]
            ]
            if len(matches) > 1 or (
                matches
                and (
                    matches[0].get("path")
                    or matches[0].get("service") not in {route["lastApplied"], origin}
                )
            ):
                raise DomainError(
                    "route_conflict",
                    "This route was changed outside MediaHub; automatic changes are paused",
                    409,
                )
            records = await self.call(
                "GET",
                "/zones/" + route["zoneId"] + "/dns_records",
                params={"name": route["hostname"], "per_page": 100},
            )
            target = route["tunnelId"] + ".cfargotunnel.com"
            if records and (
                len(records) != 1
                or records[0].get("type") != "CNAME"
                or records[0].get("content", "").rstrip(".") != target
                or not records[0].get("proxied")
            ):
                raise DomainError(
                    "dns_conflict",
                    "An existing DNS record uses this hostname; it was not overwritten",
                    409,
                )
            if not records:
                await self.call(
                    "POST",
                    "/zones/" + route["zoneId"] + "/dns_records",
                    {
                        "type": "CNAME",
                        "name": route["hostname"],
                        "content": target,
                        "proxied": True,
                        "ttl": 1,
                    },
                )
            rule = matches[0] if matches else {"hostname": route["hostname"]}
            changed = rule.get("service") != origin
            rule["service"] = origin
            if not matches:
                if origin.startswith("https:"):
                    rule["originRequest"] = {"caPool": route["caPool"]}
                ingress.insert(0, rule)
            if changed:
                latest = await self.call("GET", prefix + "/configurations")
                if latest.get("version") != remote.get("version") or latest.get(
                    "config"
                ) != remote.get("config"):
                    raise DomainError(
                        "route_conflict",
                        "Tunnel configuration changed during synchronization; retry after reviewing it",
                        409,
                    )
                await self.call("PUT", prefix + "/configurations", {"config": config})
                self.svc.events.record(
                    "cloudflare.route_synced", route["id"], "Linked app origin synchronized"
                )
            route.update(
                lastApplied=origin,
                status="synced",
                message="App route is up to date",
                checkedAt=int(time.time()),
            )
            if route["packageId"] == "mediahub":
                self.allow_hub_origin(route["hostname"])
            # Publishing this app hostname explicitly configures its optional external address.
            if route["packageId"] != "mediahub":
                key = "app_address:" + route["packageId"]
                with self.svc.sessions.begin() as db:
                    row = db.scalar(select(Setting).where(Setting.key == key))
                    if row is None:
                        db.add(
                            Setting(key=key, value={"externalUrl": "https://" + route["hostname"]})
                        )
                    elif row.value.get("externalUrl", "") in {
                        "",
                        route.get("previousExternalUrl", ""),
                        "https://" + route["hostname"],
                    }:
                        row.value = {"externalUrl": "https://" + route["hostname"]}
        except DomainError as error:
            route.update(status="error", message=error.message, checkedAt=int(time.time()))

    async def sync(self, force=False):
        async with self.lock:
            if not self.configured():
                return self.public()
            state = self.state()
            for route in state["routes"]:
                if not (force or route["autoSync"]):
                    continue
                try:
                    origin = await self.origin(route["packageId"])
                    # No Cloudflare requests when the app endpoint is unchanged.
                    if (
                        force
                        or route.get("status") != "synced"
                        or origin != route.get("lastApplied")
                    ):
                        await self.reconcile_route(state, route, origin)
                except DomainError as error:
                    route.update(status="error", message=error.message, checkedAt=int(time.time()))
                self.save(state)
            self.monitor_routes(state)
            return self.public()

    async def sync_vpn_dns(self, force=False):
        async with self.lock:
            if not self.configured():
                return self.public()
            state = self.state()
            rows = state.get("vpnRecords", [])
            if rows:
                await cloudflare_vpn_dns.refresh_profiles(self, force=force)
                for row in rows:
                    if force or row["autoSync"]:
                        await cloudflare_vpn_dns.reconcile(self, row, force=force)
                        self.save(state)
            return self.public()

    async def poll(self):
        while True:
            try:
                await self.sync()
                await self.sync_vpn_dns()
            except (DomainError, OSError, ValueError):
                self.svc.events.record(
                    "cloudflare.sync_failed",
                    "cloudflare",
                    "Cloudflare background synchronization failed; check app configuration",
                    "warning",
                )
            await asyncio.sleep(60)


@router.get("")
async def status(request: Request):
    return result(await services(request).cloudflare_management.discover())


@router.post("/discover")
async def discover(request: Request):
    return result(await services(request).cloudflare_management.discover(force=True))


@router.post("/tunnels/{tunnel_id}/adopt")
async def adopt(tunnel_id: UUID, request: Request):
    return result(await services(request).cloudflare_management.adopt(str(tunnel_id)))


@router.post("/routes/discovered")
async def bind_discovered(body: DiscoveredRoute, request: Request):
    return result(await services(request).cloudflare_management.bind_discovered(body))


@router.put("/credentials")
async def credentials(body: Credentials, request: Request):
    return result(await services(request).cloudflare_management.credentials(body))


@router.delete("/credentials")
async def disconnect(request: Request):
    manager = services(request).cloudflare_management
    async with manager.lock:
        manager.store.delete("api_token")
        return result(manager.public())


@router.post("/tunnels")
async def create(body: NewTunnel, request: Request):
    return result(await services(request).cloudflare_management.create(body.name))


@router.post("/publish", status_code=202)
async def publish(body: PublishApp, request: Request):
    return result(await services(request).cloudflare_management.publish(body))


@router.post("/vpn-dns")
async def create_vpn_dns(body: cloudflare_vpn_dns.VPNRecord, request: Request):
    return result(await cloudflare_vpn_dns.create(services(request).cloudflare_management, body))


@router.put("/vpn-dns/{record_id}")
async def vpn_dns_mode(record_id: str, body: RouteMode, request: Request):
    manager = services(request).cloudflare_management
    async with manager.lock:
        state = manager.state()
        row = next((row for row in state.get("vpnRecords", []) if row["id"] == record_id), None)
        if not row:
            raise DomainError("dns_not_found", "VPN DNS record not found", 404)
        row["autoSync"] = body.autoSync
        manager.save(state)
        return result(manager.public())


@router.post("/dns")
async def create_dns(body: DNSRecord, request: Request):
    return result(await services(request).cloudflare_management.dns_record(body))


@router.post("/tunnels/{tunnel_id}/install-connector")
async def install_connector(tunnel_id: UUID, request: Request):
    from mediahub.cloudflare_connector import install

    manager = services(request).cloudflare_management
    async with manager.lock:
        connector = await install(manager, str(tunnel_id))
        state = manager.state()
        state.setdefault("connectors", {})[str(tunnel_id)] = connector
        manager.save(state)
        return result(manager.public())


@router.post("/tunnels/{tunnel_id}/token")
async def connector_token(tunnel_id: UUID, request: Request):
    manager = services(request).cloudflare_management
    state = manager.state()
    token = await manager.call("GET", manager.prefix(state, str(tunnel_id)) + "/token")
    return Response(
        str(token),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": 'attachment; filename="cloudflared-token.txt"',
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )


@router.post("/routes")
async def bind(body: RouteInput, request: Request):
    return result(await services(request).cloudflare_management.bind(body))


@router.put("/routes/{route_id}")
async def mode(route_id: str, body: RouteMode, request: Request):
    manager = services(request).cloudflare_management
    async with manager.lock:
        state = manager.state()
        row = next((item for item in state["routes"] if item["id"] == route_id), None)
        if not row:
            raise DomainError("route_not_found", "Route not found", 404)
        row["autoSync"] = body.autoSync
        manager.save(state)
        return result(manager.public())


@router.post("/sync")
async def sync(request: Request):
    manager = services(request).cloudflare_management
    await manager.sync(force=True)
    return result(await manager.sync_vpn_dns(force=True))
