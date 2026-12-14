"""Read-only checks for the two HTTPS packages managed by the host installer."""

import asyncio
import json
import ssl
import time
from urllib.parse import urlsplit

import httpx

from mediahub.errors import DomainError
from mediahub.mediaseed_api import app_origin

# Only probe the host's own published ports, never an address supplied by a browser.
SERVICES = {
    "video-downloader": ("mediahub-videodownloader", "videodownloader-server", "app", 18810),
    "mediaupload": ("mediahub-mediaupload-gateway-1", "mediahub-mediaupload", "gateway", 18820),
}


def package_origin(base_url, port):
    try:
        origin = app_origin(base_url)
        if origin and urlsplit(origin).scheme == "https":
            host = urlsplit(origin).hostname
            return f"https://[{host}]:{port}" if ":" in host else f"https://{host}:{port}"
    except ValueError:
        pass
    return None


async def contact(app, origin, ca_file):
    try:
        verify = ssl.create_default_context(cafile=str(ca_file)) if ca_file else True
        async with httpx.AsyncClient(
            timeout=2, follow_redirects=False, trust_env=False, verify=verify
        ) as client:
            async with client.stream("GET", origin + "/healthz") as response:
                if app == "mediaupload":
                    # The external gateway requires login. Its Docker health check
                    # independently requests the internal app's /healthz via /ready.
                    return (
                        response.status_code == 401
                        and response.headers.get("www-authenticate") == 'Basic realm="MediaUpload"'
                    )
                if response.status_code != 200:
                    return False
                body = bytearray()
                async for part in response.aiter_bytes():
                    if len(body) + len(part) > 4096:
                        return False
                    body.extend(part)
                data = json.loads(body)
                return isinstance(data, dict) and data.get("status") == "ok"
    except (httpx.HTTPError, OSError, ValueError):
        return False


async def observe_package(svc, app, job):
    name, project, service, port = SERVICES[app]
    origin = package_origin(svc.config.base_url, port)
    observation = {
        "installed": job.get("state") == "succeeded",
        "running": None,
        "ready": None,
        "observedAt": time.time(),
        "url": None,
    }
    try:
        async with asyncio.timeout(4):
            info = await svc.managed_apps.docker("GET", f"/containers/{name}/json", missing=True)
            if info is None:
                return {**observation, "installed": False}
            labels = info.get("Config", {}).get("Labels") or {}
            if (
                labels.get("com.docker.compose.project") != project
                or labels.get("com.docker.compose.service") != service
            ):
                return observation
            state = info.get("State") or {}
            observation["installed"] = True
            if state.get("Restarting") or state.get("Paused") or state.get("Dead"):
                return {**observation, "ready": False}
            running = state.get("Running")
            if not isinstance(running, bool):
                return observation
            observation.update(
                running=running, startedAt=state.get("StartedAt") if running else None
            )
            if not running:
                return {**observation, "ready": False}
            saved = job.get("url", origin)
            if not origin or not isinstance(saved, str) or saved.rstrip("/") != origin:
                return observation
            health = (state.get("Health") or {}).get("Status")
            reached = await contact(app, origin, svc.config.agent_ca_file)
            ready = reached and (
                health == "healthy"
                if app == "mediaupload"
                else health not in ("starting", "unhealthy")
            )
            observation.update(ready=ready, url=origin if ready else None)
    except (DomainError, TimeoutError):
        pass
    return observation
