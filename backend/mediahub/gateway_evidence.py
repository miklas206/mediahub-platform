"""Independent observations for app domains. No credentials or host addresses leave the Hub."""

import asyncio
import ipaddress
import ssl
import time
from urllib.parse import urlsplit

import httpx

NETWORKS = tuple(
    ipaddress.IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


async def check_local(origin: dict) -> bool:
    """Check only the server-resolved, installed app. Never follow a redirect."""
    try:
        address = origin["upstream"]
        parsed = urlsplit(address)
        ip = ipaddress.IPv4Address(parsed.hostname)
        if (
            parsed.scheme not in {"https", "http"}
            or not any(ip in net for net in NETWORKS)
            or parsed.path not in ("", "/")
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            return False
        verify = (
            ssl.create_default_context(cadata=origin["caPem"]) if parsed.scheme == "https" else True
        )
        async with (
            asyncio.timeout(3),
            httpx.AsyncClient(
                timeout=2, verify=verify, follow_redirects=False, trust_env=False
            ) as client,
        ):
            response = await client.head(address + ("" if address.endswith("/") else "/"))
            # A login challenge or an app that does not implement HEAD still answered.
            return 200 <= response.status_code < 400 or response.status_code in {401, 403, 405}
    except (TimeoutError, KeyError, ValueError, TypeError, OSError, httpx.HTTPError):
        return False


def tunnel_snapshot(manager, monitor):
    """Only explicit, managed tunnels. Remote discovery grants no ownership."""
    state = manager.state()
    seen = state.get("discovery", {})
    valid = 0 <= time.time() - (seen.get("checkedAt") or 0) <= 360 and not any(
        item.get("resource") == "tunnels" for item in seen.get("issues", [])
    )
    known = {row["id"]: row for row in seen.get("tunnels", [])} if valid else {}
    output = []
    for tunnel in state.get("tunnels", []):
        key = tunnel["id"]
        remote = known.get(key, {})
        phase = remote.get("connection")
        output.append(
            {
                "name": tunnel["name"],
                "connected": phase == "healthy"
                if phase in ("healthy", "degraded", "down", "inactive")
                else None,
                "hostnames": [
                    row["hostname"] for row in state.get("routes", []) if row.get("tunnelId") == key
                ],
            }
        )
    # Existing metrics are independent of any specific tunnel identity.
    if getattr(monitor, "status_url", None):
        data = monitor.cached or {}
        current = 0 <= time.time() - (data.get("checkedAt") or 0) <= 90
        output.append(
            {
                "name": "cloudflared",
                "connected": bool(data["connections"])
                if current and data.get("metricsReachable") and type(data.get("connections")) is int
                else None,
                "hostnames": [],
            }
        )
    return output
