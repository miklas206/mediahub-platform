"""Administrator-requested checks inside the installed media server, as its own user."""

import asyncio
import json
import re
import time
from datetime import datetime
from pathlib import PurePosixPath

import httpx
from mediahub.errors import DomainError

from agent.library import JellyfinIndex
from agent.plex_libraries import PlexLibraries

# The command, user, mount and container never come from the HTTP request.
# Do not follow links, return absolute filenames or start a library scan.
CHECK = r"""
exec 2>/dev/null
test -d "$1" && test ! -L "$1" || { printf missing; exit; }
test -r "$1" && test -x "$1" || { printf denied; exit; }
entry=$(find -P "$1" -xdev -mindepth 1 -maxdepth 1 -printf x -quit) || exit 1
test -n "$entry" || { printf empty; exit; }
sample=$(find -P "$1" -xdev -maxdepth 4 -type f -readable \( -iname '*.mkv' -o -iname '*.mp4' -o -iname '*.m4v' -o -iname '*.avi' -o -iname '*.mov' -o -iname '*.ts' -o -iname '*.webm' -o -iname '*.m2ts' \) -printf 'sample:%f' -quit)
result=$?
if test -n "$sample"; then printf '%s' "$sample"
elif test "$result" = 0; then printf noSample
else printf partial; fi
"""
ROOT = re.compile(r"/(?:movies|tv|media/(?:(?:movies|tv|other)/[1-9]\d{0,3}|nas/[a-f0-9]{24}))")
HEX = re.compile(r"[0-9a-f]{64}")
ERRORS = (ValueError, KeyError, TypeError, AttributeError, OSError, httpx.HTTPError, DomainError)


def title(value):
    if not isinstance(value, str):
        return None
    return "".join(c for c in value[:256] if c.isprintable()).strip() or None


def stamp(value):
    if isinstance(value, str) and len(value) < 48:
        try:
            when = datetime.fromisoformat(value)
            if when.tzinfo:
                return when.isoformat()
        except ValueError:
            pass
    return None


def parse_check(output):
    value = output.decode("utf-8", "replace")
    if value in ("missing", "denied", "empty", "noSample", "partial"):
        return {"state": value}
    if value.startswith("sample:"):
        name = title(value[7:])
        if name and "/" not in name and "\\" not in name:
            return {"state": "sample", "sample": name}
    return {"state": "unknown"}


def same_mount(info, path, source):
    mounts = [row for row in info.get("Mounts", []) if row.get("Destination") == path]
    return (
        ROOT.fullmatch(path)
        and len(mounts) == 1
        and mounts[0].get("RW") is False
        and mounts[0].get("Type") == "bind"
        and mounts[0].get("Source") == source
    )


async def probe(client, cid, user, root):
    reply = await client.post(
        f"/containers/{cid}/exec",
        json={
            "User": user,
            "AttachStdout": True,
            "AttachStderr": False,
            "Tty": True,
            "Cmd": ["/usr/bin/timeout", "-k", "1", "3", "/bin/sh", "-c", CHECK, "check", root],
        },
    )
    key = reply.raise_for_status().json()["Id"]
    if not HEX.fullmatch(key):
        raise ValueError()
    output = bytearray()
    async with client.stream(
        "POST", f"/exec/{key}/start", json={"Detach": False, "Tty": True}
    ) as reply:
        reply.raise_for_status()
        async for part in reply.aiter_bytes():
            if len(output) + len(part) > 1024:
                raise ValueError()
            output.extend(part)
    meta = (await client.get(f"/exec/{key}/json")).raise_for_status().json()
    if (
        meta.get("ContainerID") != cid
        or meta.get("Running") is not False
        or meta.get("ExitCode") != 0
    ):
        return {"state": "unknown"}
    return parse_check(output)


async def folders(socket, info, roots, libraries):
    cid, user = info["Id"], info.get("Config", {}).get("User") or ""
    if not socket or not HEX.fullmatch(cid) or not re.fullmatch(r"[1-9]\d{0,5}:[1-9]\d{0,5}", user):
        raise DomainError("library_user", "Check the media server account and Docker access", 409)
    limit = asyncio.Semaphore(3)
    async with httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(uds=str(socket)),
        base_url="http://docker",
        timeout=5,
        trust_env=False,
    ) as client:

        async def read(path):
            result = {
                "path": path,
                "libraries": [
                    title(row["name"])
                    for row in libraries
                    if any(
                        isinstance(loc, str)
                        and ".." not in PurePosixPath(loc).parts
                        and PurePosixPath(loc).is_relative_to(path)
                        for loc in row["locations"]
                    )
                ],
            }
            if not same_mount(info, path, roots[path]):
                return {**result, "state": "missing"}
            try:
                async with limit:
                    return {**result, **await probe(client, cid, user, path)}
            except ERRORS:
                return {**result, "state": "unknown"}

        paths = sorted(roots)
        return await asyncio.gather(*(read(path) for path in paths[:24]))


async def plex(runtime):
    catalog = PlexLibraries(runtime)
    control = catalog.control
    policy = control.policy()
    info = await control.inspect(policy)
    if not info["State"].get("Running"):
        return {"state": "stopped"}
    if not await control.storage_verified(policy):
        return {"state": "storage"}
    roots = catalog.roots(policy)
    sources = {m.target: m.source for m in policy.mounts if m.target in roots and m.readOnly}
    report = {"state": "offline", "claimed": None}
    libraries = []
    try:
        identity = await control.plex_get(policy, "/identity")
        claimed = {"0": False, "1": True}.get(identity.get("claimed"))
        report.update(state="account", claimed=claimed)
        sections = await catalog.sections(policy)
        libraries = [
            {
                "name": row.get("title"),
                "locations": [loc.get("path") for loc in row.findall("Location")],
            }
            for row in sections
        ]
        report.update(state="ready", libraries=len(sections))
    except ERRORS:
        pass
    report["folders"] = await folders(control.socket, info, sources, libraries)
    confirm = await control.inspect(policy)
    return confirmed(report, info, confirm, len(sources))


def confirmed(report, before, after, total):
    if (
        before["Id"] != after["Id"]
        or not after["State"].get("Running")
        or before["State"]["StartedAt"] != after["State"]["StartedAt"]
        or before.get("Mounts") != after.get("Mounts")
    ):
        return {"state": "changed"}
    return {**report, "total": total, "checkedAt": int(time.time())}


async def recent(index):
    summary = {}
    try:
        tasks = await index.query("/ScheduledTasks")
        task = next((row for row in tasks if row.get("Key") == "RefreshLibrary"), None)
        if task:
            last = task.get("LastExecutionResult") or {}
            summary["scan"] = {
                "running": task["State"] == "Running",
                "ended": stamp(last.get("EndTimeUtc")),
                "success": {"Completed": True, "Failed": False, "Cancelled": False}.get(
                    last.get("Status")
                ),
            }
    except ERRORS:
        pass
    try:
        data = await index.query(
            "/Items",
            {
                "Recursive": "true",
                "Limit": 1,
                "IncludeItemTypes": "Movie,Episode",
                "Fields": "DateCreated",
                "SortBy": "DateCreated",
                "SortOrder": "Descending",
            },
        )
        if data.get("Items"):
            item = data["Items"][0]
            summary["latest"] = {
                "name": title(item.get("Name")),
                "at": stamp(item.get("DateCreated")),
            }
        elif data.get("TotalRecordCount") == 0:
            summary["latest"] = None
    except (IndexError, *ERRORS):
        pass
    return summary


async def jellyfin(apps):
    index = JellyfinIndex(apps)
    state = await index.connect()
    if state != "ready":
        return {"state": state}
    info = index.inspected
    report = {"state": "offline"}
    libraries = []
    try:
        async with httpx.AsyncClient(timeout=3, trust_env=False, follow_redirects=False) as client:
            async with client.stream("GET", index.base + "/System/Info/Public") as response:
                response.raise_for_status()
                body = bytearray()
                async for part in response.aiter_bytes():
                    if len(body) + len(part) > 32768:
                        raise ValueError()
                    body.extend(part)
                public = json.loads(body)
            if public.get("Id"):
                report["state"] = "key"
                if public.get("StartupWizardCompleted") is False:
                    report["state"] = "wizard"
                else:
                    try:
                        state, _, libraries = await index.inventory()
                        if state == "ready":
                            report.update(state="ready", libraries=len(libraries))
                            report.update(await recent(index))
                        elif state != "key":
                            return {"state": "changed"}
                    except ERRORS:
                        report["state"] = "key"
    except ERRORS:
        pass
    report["folders"] = await folders(apps.socket, info, index.mounts, libraries)
    after = await apps.request("GET", "/containers/mediahub-jellyfin/json")
    apps.verify(after, apps.record("jellyfin"))
    return confirmed(report, info, after, len(index.mounts))


async def inspect_library(provider, runtime, apps):
    owner = runtime if provider == "plex" else apps
    if getattr(owner, "checking_library", False):
        raise DomainError("library_busy", "A library check is already in progress", 409)
    owner.checking_library = True
    try:
        async with asyncio.timeout(22):
            return await (plex(runtime) if provider == "plex" else jellyfin(apps))
    except TimeoutError:
        return {"state": "timeout"}
    finally:
        owner.checking_library = False
