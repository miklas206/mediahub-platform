"""Bridge an authenticated app to matching libraries on its own Docker host."""

import hmac
import re
from typing import Literal

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select

from mediahub.api import administrator, result, services
from mediahub.apps.library import LibraryKey, LibraryRequest, LibrarySource, fingerprint
from mediahub.container_apps_api import target
from mediahub.db import Setting, User
from mediahub.errors import DomainError
from mediahub.sso import session_identity

router = APIRouter()
SEED = "org.mediahub.mediaseed"


def mounts(row):
    return {
        item["Destination"]: item["Source"]
        for item in row.get("Mounts", [])
        if item.get("Type") == "bind"
        and item.get("RW") is True
        and item.get("Source", "").startswith("/")
        and item.get("Destination")
    }


def seed_sources(rows, purpose="download"):
    apps, clients = [], []
    for row in rows:
        if not row.get("State", {}).get("Running"):
            continue
        labels = row["Config"]["Labels"]
        if (
            labels.get("org.mediahub.mediavpn.seedbox") == "mediaseed"
            or labels.get("com.docker.compose.service") == "qbittorrent"
        ):
            clients.append(mounts(row))
        elif labels.get("com.docker.compose.service") == "app":
            apps.append(mounts(row))
    if len(apps) != 1 or len(clients) > 1:
        return []
    # The embedded upload engine can still publish files while the VPN client is stopped.
    result = []
    for path, source in apps[0].items():
        match = re.fullmatch(r"/downloads/media/([a-zA-Z0-9-]{1,64})", path)
        if not match or (clients and clients[0].get(path) != source):
            continue
        location = match[1]
        if purpose == "upload" and apps[0].get("/exports/media/" + location, source) != source:
            continue
        result.append(
            LibrarySource(
                location=location,
                root=fingerprint(source),
                prefix="files" if location.startswith("nas-") else "",
            )
        )
    return result


async def upload_sources(svc, request):
    # The independent gateway has one administrator. Its service token is valid
    # only here, and is never the gateway password or the gateway token.
    root = svc.platform_update.root
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    try:
        if not root or scheme.lower() != "bearer" or not re.fullmatch(r"[a-f0-9]{64}", token):
            raise ValueError()
        expected = (root / "mediaupload-library.sha256").read_text().strip()
        if not hmac.compare_digest(expected, fingerprint(token)):
            raise ValueError()
    except (OSError, ValueError, TypeError):
        raise DomainError(
            "forbidden", "Connect MediaUpload through its MediaHub installer", 403
        ) from None
    row = await svc.managed_apps.docker(
        "GET", "/containers/mediahub-mediaupload-app-1/json", missing=True
    )
    labels = (row or {}).get("Config", {}).get("Labels", {})
    if not (
        row
        and row.get("State", {}).get("Running")
        and labels.get("com.docker.compose.project") == "mediahub-mediaupload"
        and labels.get("com.docker.compose.service") == "app"
    ):
        raise DomainError("library_owner", "Verify the MediaUpload installation", 409)
    source = mounts(row).get("/exports/library", "")
    if not source.endswith("/MediaUpload"):
        return []
    return [
        LibrarySource(
            location="library-export",
            prefix="MediaUpload",
            root=fingerprint(source.removesuffix("/MediaUpload")),
        )
    ]


@router.post("/library/inspection/{provider}", dependencies=[Depends(administrator)])
async def library_inspection(provider: Literal["plex", "jellyfin"], request: Request):
    if request.url.scheme != "https":
        raise DomainError("https_required", "Use HTTPS for media libraries", 403)
    if provider == "plex":
        from mediahub.plex_api import account_target

        client = account_target(request)
    else:
        with services(request).sessions() as db:
            binding = db.scalar(
                select(Setting).where(Setting.key == "container_installation_jellyfin")
            )
            if not binding:
                raise DomainError("not_installed", "Install this app first", 409)
            client = target(request, binding.value["hostId"])
    return result(await client.request("POST", f"/v1/library/inspection/{provider}"))


@router.post("/sso/libraries/{app}")
async def library_request(app: str, body: LibraryRequest, request: Request):
    svc = services(request)
    if request.url.scheme != "https":
        raise DomainError("https_required", "Use HTTPS for media libraries", 403)
    if app == "mediaseed":
        public = session_identity(request, SEED)["data"]
        with svc.sessions() as db:
            user = db.get(User, public["id"])
            if (
                not user
                or user.role != "administrator"
                or public.get("role") != "administrator"
                or public.get("scope")
            ):
                raise DomainError("forbidden", "MediaHub administrator access required", 403)
        sources = seed_sources(await svc.managed_apps.containers(SEED), body.purpose)
    elif app == "mediaupload" and body.purpose == "upload":
        sources = await upload_sources(svc, request)
    else:
        raise DomainError("not_found", "Unknown app", 404)
    if not sources:
        return result({"state": "storage", "libraries": []})
    payload = {**body.model_dump(), "sources": [row.model_dump() for row in sources]}
    return result(await target(request, "local").request("POST", "/v1/library", payload))


@router.get("/container-apps/jellyfin/library-key", dependencies=[Depends(administrator)])
async def library_key_status(request: Request):
    state = await target(request, "local").request("GET", "/v1/library/key")
    return result({"configured": state.get("configured") is True})


@router.put("/container-apps/jellyfin/library-key", dependencies=[Depends(administrator)])
async def library_key(body: LibraryKey, request: Request):
    key = body.key.get_secret_value()
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
        raise DomainError("invalid_key", "Check the Jellyfin API key", 422)
    return result(await target(request, "local").request("PUT", "/v1/library/key", {"key": key}))


@router.delete("/container-apps/jellyfin/library-key", dependencies=[Depends(administrator)])
async def clear_library_key(request: Request):
    return result(await target(request, "local").request("DELETE", "/v1/library/key"))
