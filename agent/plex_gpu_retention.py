"""Preview bounded Docker writable layers. Keep the current and last stopped adapter."""

import asyncio
import hashlib
import json
import re
from urllib.parse import urlencode

from mediahub.errors import DomainError

from agent.plex_gpu import NAME, PACKAGE

OLD = re.compile(r"/" + re.escape(NAME) + r"-previous-([1-9]\d{9})")
RUNTIME = re.compile(r"(/[^,]+/plex-gpu-transcoder/releases)/(\d+\.\d+\.\d+)-[a-f0-9]{16}/runtime")


def release(row):
    paths = [
        m.get("Source", "")
        for m in row["Mounts"]
        if m.get("Destination") == "/opt/plex-gpu"
        and m.get("Type") == "bind"
        and m.get("RW") is False
    ]
    return RUNTIME.fullmatch(paths[0]) if len(paths) == 1 else None


def candidate(row, current, installation):
    name = OLD.fullmatch(row.get("Name", ""))
    if not name or not re.fullmatch(r"[a-f0-9]{64}", row.get("Id", "")):
        return None
    state = row["State"]
    host = row["HostConfig"]
    labels = row["Config"]["Labels"]
    path = release(row)
    active = release(current)
    if (
        not path
        or not active
        or active[1] != path[1]
        or row["Id"] == current["Id"]
        or labels.get("org.mediahub.package") != PACKAGE
        or labels.get("org.mediahub.plex.installation") != installation
        or host.get("Privileged") is not False
        or host.get("ReadonlyRootfs") is not True
        or state.get("Status") != "exited"
        or state.get("Running") is not False
        or state.get("Restarting")
        or state.get("Paused")
        or type(row.get("SizeRw")) is not int
        or row["SizeRw"] < 0
    ):
        return None
    return (int(name[1]), row["Id"], path[2], row["SizeRw"])


async def inventory(gpu):
    record = gpu.registration()
    if not record:
        return None
    current, _ = await gpu.owned(record)
    control = gpu.runtime.control
    installation = record["plexInstallationId"]
    filters = {
        "label": [
            "org.mediahub.package=" + PACKAGE,
            "org.mediahub.plex.installation=" + installation,
        ],
        "name": ["^/" + NAME + "-previous-"],
    }
    query = urlencode({"all": 1, "filters": json.dumps(filters)})
    items = await control.docker("GET", "/containers/json?" + query)
    if len(items) > 128:
        raise DomainError("plex_gpu_many", "Review the adapter history on this host", 409)
    slots = asyncio.Semaphore(4)

    async def inspect(item):
        identifier = item.get("Id", "")
        if not re.fullmatch("[a-f0-9]{64}", identifier):
            return None
        async with slots:
            row = await control.docker("GET", f"/containers/{identifier}/json?size=1")
            if row["Id"] != identifier:
                return None
            return candidate(row, current, installation)

    records = sorted(
        filter(None, await asyncio.gather(*(inspect(item) for item in items))), reverse=True
    )
    # Reserve the most recent predecessor even if it is still stopping or not verifiable.
    newest = max(
        (
            int(match[1])
            for item in items
            for name in item.get("Names", [])
            if (match := OLD.fullmatch(name))
        ),
        default=None,
    )
    previous = next((x for x in records if x[0] == newest), None)
    old = [row for row in records if row[0] != newest] if previous else []
    digest = hashlib.sha256(json.dumps([current["Id"], previous, old]).encode()).hexdigest()
    return (
        {
            "rollback": previous[2] if previous else None,
            "count": len(old),
            "bytes": sum(r[3] for r in old),
            "revision": digest,
        },
        old,
        current,
    )


async def manage(gpu, body):
    async with gpu.lock:
        info = await inventory(gpu)
        if not info:
            if body.revision:
                raise changed()
            return {"rollback": None, "bytes": 0, "count": 0}
        public, old, current = info
        if not body.revision:
            return public
        if not body.confirm or body.revision != public["revision"] or not public["rollback"]:
            raise changed()
        control = gpu.runtime.control
        record = gpu.registration()
        if (
            not record
            or not current["State"].get("Running")
            or current["State"].get("Health", {}).get("Status") != "healthy"
        ):
            raise changed()
        for item in old:
            identifier = item[1]
            latest, _ = await gpu.owned(record)
            row = await control.docker("GET", f"/containers/{identifier}/json?size=1")
            if (
                latest["Id"] != current["Id"]
                or candidate(row, current, record["plexInstallationId"]) != item
            ):
                raise changed()
            # Docker rejects concurrent starts. No force, volume or image removal.
            await control.docker("DELETE", f"/containers/{identifier}?force=0&v=0")
        return {"removed": len(old), "bytes": public["bytes"], "rollback": public["rollback"]}


def changed():
    return DomainError("plex_gpu_changed", "Check adapter versions again before removal", 409)
