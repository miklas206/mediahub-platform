"""Fresh work counts and a short maintenance lease for managed updates."""

import hashlib
import hmac
import ssl
import time

import httpx
from packaging.version import Version

from mediahub.errors import DomainError

SEED = "org.mediahub.mediaseed"
LABELS = {
    "conversions": "conversions",
    "uploads": "uploads",
    "moves": "file moves",
    "requests": "changes in progress",
    "downloads": "active downloads",
    "playbacks": "active playbacks",
    "maintenance": "other updates",
    "unavailable": "unverified work status",
}


SINGULAR = {
    "conversions": "conversion",
    "uploads": "upload",
    "moves": "file move",
    "requests": "change in progress",
    "downloads": "active download",
    "playbacks": "active playback",
    "maintenance": "other update",
}


def waiting_message(item, blockers):
    if "unavailable" in blockers:
        return item["name"] + " is waiting for a verified count of active jobs"
    return (
        item["name"]
        + " is waiting for "
        + ", ".join(
            f"{blockers[key]} {label if blockers[key] != 1 else SINGULAR[key]}"
            for key, label in LABELS.items()
            if blockers.get(key)
        )
    )


class UpdateAdmission:
    def __init__(self, svc):
        self.svc = svc

    async def work(self, item, owner, action):
        if item["kind"] not in {"managed", "plex"}:
            return {}, False
        try:
            if item["kind"] == "plex":
                adapter = self.svc.apps.adapter(item["id"])
                client = adapter.client_factory(adapter.host_id)
                if not client.trusted_transport:
                    raise DomainError(
                        "agent_tls_required", "Plex requires a trusted HTTPS Agent", 409
                    )
                report = await client.request("GET", "/v1/plex/status")
                plex = report["plex"]
                count = plex.get("activeStreams")
                if plex.get("running") is False:
                    return {}, False
                if type(count) is not int or count < 0:
                    return {"unavailable": 1}, False
                return ({"playbacks": count} if count else {}), False
            if not self.svc.shared_vpn.seed_installed():
                return {}, False
            return await self.seed(item, owner, action)
        except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, DomainError):
            return {"unavailable": 1}, False

    async def seed(self, item, owner, action):
        policy = self.svc.managed_apps.policy[SEED]
        app = item.get("package", "").rsplit(".", 1)[-1]
        if app not in {"mediaseed", "mediavpn"}:
            app = self.svc.apps.get(item["id"])["packageId"].rsplit(".", 1)[-1]
        if app not in {"mediaseed", "mediavpn"} or not policy.integrationTokenFile:
            raise ValueError()
        if action in {"check", "hold"}:
            rows = await self.svc.managed_apps.containers(SEED)
            (primary,) = [
                row
                for row in rows
                if row["Config"]["Labels"].get("com.docker.compose.service") == "app"
            ]
            if primary["State"].get("Running") is False and not primary["State"].get("Restarting"):
                return {}, False
            # The first upgrade from a pre-gate version still uses the host's
            # final owned-worker check after closing intake. Never catch a
            # failed response from a newer release as legacy support.
            installed = primary["Config"]["Labels"].get("org.mediahub.app.version")
            if installed and Version(installed) < Version("0.1.50"):
                return {}, False

        # Only the operator's configured TLS origin can receive this signed
        # operation. No session cookies, API keys or paths are sent.
        config = self.svc.config
        origin = config.sso_app_urls[SEED]
        if not origin.startswith("https://"):
            raise ValueError()
        token = policy.integrationTokenFile.read_bytes().strip()
        if len(token) < 32:
            raise ValueError()
        at = int(time.time())
        data = f"mediahub-maintenance-v1:{app}:{action}:{owner}:{at}"
        signature = hmac.new(token, data.encode(), hashlib.sha256).hexdigest()
        verify = (
            ssl.create_default_context(cafile=str(config.agent_ca_file))
            if config.agent_ca_file
            else True
        )
        async with httpx.AsyncClient(
            verify=verify, trust_env=False, timeout=15, follow_redirects=False
        ) as client:
            response = await client.post(
                origin + "/api/hub/maintenance",
                headers={"X-MediaHub-Job": signature},
                json={"app": app, "owner": owner, "action": action, "at": at},
            )
            response.raise_for_status()
            result = response.json()
        blockers = result["blockers"]
        if not isinstance(blockers, dict) or any(
            key not in LABELS or type(count) is not int or not 1 <= count <= 1000000
            for key, count in blockers.items()
        ):
            raise ValueError()
        if type(result["held"]) is not bool or (
            action == "hold" and not blockers and not result["held"]
        ):
            raise ValueError()
        return blockers, result["held"]
