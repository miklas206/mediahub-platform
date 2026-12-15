"""Verify managed read-only mounts and round-trip one exact library file."""

import asyncio
import json
import re
from pathlib import PurePosixPath

import httpx
from mediahub.apps.library import fingerprint, safe_path
from mediahub.errors import DomainError
from mediahub.secret_store import SecretStore

from agent.plex_libraries import PlexLibraries

PAGE = 40
KEY = "jellyfin_api"


def choices(provider, sources, mounts, libraries):
    """Match mount roots, then intersect the two path prefixes under that root."""
    output = {}
    for library in libraries:
        if library["type"] not in {"movie", "show", "movies", "tvshows", "mixed", "homevideos"}:
            continue
        for path in library["locations"]:
            if not isinstance(path, str) or not path.startswith("/") or not safe_path(path[1:]):
                continue
            directory = PurePosixPath(path)
            matching = [root for root in mounts if directory.is_relative_to(root)]
            if not matching:
                continue
            root = max(matching, key=len)
            for source in sources:
                if fingerprint(mounts[root]) != source.root:
                    continue
                publishing = PurePosixPath(root) / source.prefix
                if publishing.is_relative_to(directory):
                    dest, folder = publishing, ""
                elif directory.is_relative_to(publishing):
                    dest, folder = directory, str(directory.relative_to(publishing))
                else:
                    continue
                if any(dest.is_relative_to(other) and other != root for other in mounts):
                    continue
                key = fingerprint(
                    json.dumps(
                        [
                            provider,
                            library["id"],
                            library["revision"],
                            source.model_dump(),
                            str(dest),
                        ],
                        sort_keys=True,
                    )
                )
                output[key] = (
                    {
                        "id": key,
                        "provider": provider,
                        "location": source.location,
                        "folder": folder,
                        "path": str(dest),
                        "name": library["name"][:160],
                        "type": library["type"],
                    },
                    library["id"],
                )
                if len(output) > 200:
                    raise DomainError("library_limit", "Too many library locations", 409)
    return output


class PlexIndex:
    def __init__(self, runtime):
        self.catalog = PlexLibraries(runtime)
        self.control = self.catalog.control

    async def inventory(self):
        self.policy = self.control.policy()
        policy = self.policy
        if not await self.control.storage_verified(policy):
            return "storage", {}, []
        info = await self.catalog.inventory()
        if not info["available"]:
            return "stopped", {}, []
        roots = self.catalog.roots(policy)
        return (
            "ready",
            {m.target: m.source for m in policy.mounts if m.target in roots},
            info["libraries"],
        )

    async def scan(self, section, path):
        await self.control.plex_get(self.policy, f"/library/sections/{section}/refresh")

    async def check(self, section, path, kind, offset):
        root = await self.control.plex_get(
            self.policy,
            f"/library/sections/{section}/all",
            params={
                "type": 4 if kind == "show" else 1,
                "sort": "addedAt:desc",
                "X-Plex-Container-Start": offset,
                "X-Plex-Container-Size": PAGE,
            },
        )
        found = any(item.get("file") == str(path) for item in root.iter("Part"))
        return found, next_page(offset, len(root), int(root.get("totalSize", "0")))


def next_page(offset, size, total):
    if (
        size
        and offset + size <= 1_000_000
        and (offset + size < total or (not total and size >= PAGE))
    ):
        return offset + size
    return 0


class JellyfinIndex:
    def __init__(self, apps):
        self.apps = apps
        self.store = SecretStore(apps.state_dir / "jellyfin-library-secrets")

    async def connect(self):
        record = self.apps.record("jellyfin")
        if not record or record["name"] != "mediahub-jellyfin":
            return "missing"
        inspected = await self.apps.request(
            "GET", "/containers/mediahub-jellyfin/json", missing=True
        )
        if not inspected:
            return "missing"
        self.apps.verify(inspected, record)
        self.inspected = inspected
        if not inspected["State"].get("Running"):
            return "stopped"
        policy = self.apps.policy()
        if not await self.apps.storage_control.storage_verified(policy):
            return "storage"
        # Do not accept the URL, port, path or credentials from the calling application.
        self.base = f"http://{policy.bindAddress}:8096"
        if record["url"] != self.base:
            return "offline"
        self.mounts = {
            m["Destination"]: m["Source"]
            for m in inspected.get("Mounts", [])
            if m["Destination"] in {"/movies", "/tv"} and not m["RW"] and m["Type"] == "bind"
        }
        self.config = fingerprint(
            next(m["Source"] for m in inspected["Mounts"] if m["Destination"] == "/config")
        )
        return "ready"

    async def query(self, path, params=None, payload=None):
        async with httpx.AsyncClient(
            base_url=self.base, timeout=4, trust_env=False, follow_redirects=False
        ) as client:
            async with client.stream(
                "GET" if payload is None else "POST",
                path,
                params=params,
                headers={
                    "Authorization": f'MediaBrowser Client="MediaHub", Device="MediaHub", DeviceId="mediahub-library", Version="1.0", Token="{self.key}"',
                    "Accept": "application/json",
                },
                json=payload,
            ) as response:
                if response.status_code in {401, 403}:
                    raise DomainError("library_key", "Check the Jellyfin API key", 409)
                response.raise_for_status()
                if payload is not None:
                    return
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 2 * 1024 * 1024:
                        raise ValueError()
                    body.extend(chunk)
                return json.loads(body)

    async def folders(self):
        rows = await self.query("/Library/VirtualFolders")
        if not isinstance(rows, list) or len(rows) > 200:
            raise ValueError()
        return [
            {
                "id": row["ItemId"],
                "name": row["Name"],
                "type": row.get("CollectionType") or "mixed",
                "locations": row["Locations"],
                "revision": fingerprint(
                    json.dumps([row["Name"], row.get("CollectionType"), sorted(row["Locations"])])
                ),
            }
            for row in rows
            if isinstance(row, dict)
            and re.fullmatch(r"[a-zA-Z0-9-]{1,64}", row.get("ItemId") or "")
            and isinstance(row.get("Locations"), list)
        ]

    async def configure(self, key):
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
            raise DomainError("library_key", "Check the Jellyfin API key", 422)
        self.key = key
        try:
            if await self.connect() != "ready":
                raise ValueError()
            await self.folders()
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
            raise DomainError(
                "jellyfin_unavailable", "Start Jellyfin and check library access", 409
            ) from None
        save = self.store.replace if self.store.status(KEY)["configured"] else self.store.put
        return save(KEY, json.dumps([self.config, key]).encode())

    async def inventory(self):
        state = await self.connect()
        if state != "ready":
            return state, {}, []
        if not self.store.status(KEY)["configured"]:
            return "key", {}, []
        config, self.key = json.loads(self.store.get(KEY))
        if config != self.config:
            return "key", {}, []
        return "ready", self.mounts, await self.folders()

    async def scan(self, section, path):
        await self.query(
            "/Library/Media/Updated",
            payload={
                "Updates": [
                    {"Path": str(path.parent), "UpdateType": "Modified"},
                    {"Path": str(path), "UpdateType": "Created"},
                ]
            },
        )

    async def check(self, section, path, kind, offset):
        rows = await self.query(
            "/Items",
            {
                "ParentId": section,
                "Recursive": "true",
                "Fields": "Path",
                "MediaTypes": "Video",
                "SortBy": "DateCreated",
                "SortOrder": "Descending",
                "StartIndex": offset,
                "Limit": PAGE,
                "EnableImages": "false",
                "EnableUserData": "false",
            },
        )
        found = any(item.get("Path") == str(path) for item in rows["Items"])
        return found, next_page(offset, len(rows["Items"]), int(rows.get("TotalRecordCount", 0)))


async def execute(index, body):
    try:
        async with asyncio.timeout(6):
            state, mounts, rows = await index.inventory()
            if state != "ready":
                return {"state": state, "libraries": []}
            options = choices(body.provider, body.sources, mounts, rows)
            if body.action == "list":
                return {
                    "state": "ready" if options else "unmapped" if rows else "empty",
                    "libraries": [choice for choice, _ in options.values()],
                }
            if body.choice not in options:
                return {"state": "changed"}
            choice, section = options[body.choice]
            path = PurePosixPath(choice["path"]) / body.file
            if body.action == "jellyfin-all":
                await index.query("/Library/Refresh", payload={})
                return {"state": "requested"}
            if body.action == "scan":
                await index.scan(section, path)
                return {"state": "requested"}
            found, offset = await index.check(section, path, choice["type"], body.offset)
            return {"state": "found" if found else "pending", "offset": 0 if found else offset}
    except DomainError as exc:
        return {"state": "key" if exc.code == "library_key" else "offline", "libraries": []}
    except (
        OSError,
        ValueError,
        KeyError,
        AttributeError,
        TypeError,
        httpx.HTTPError,
        RuntimeError,
    ):
        return {"state": "offline", "libraries": []}
