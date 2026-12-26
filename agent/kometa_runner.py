"""One-shot Kometa worker. Only the Plex network is shared, never its files."""

import asyncio
import json
import re

from mediahub.errors import DomainError

# Official v2.5.5 multi-platform manifest (linux/amd64 and linux/arm64).
IMAGE = "kometateam/kometa@sha256:864cec57d099c71a26a5a5ce2784d34d9b53874c91269c3a12df3949eab96562"
OWNER = "org.mediahub.kometa.owner"

# Keep credentials off Docker's inspect surface, arguments, volumes and logs.
# Only original posters survive the worker. Drop setup capabilities before Kometa starts.
WORKER = """
import json, os, subprocess, sys
data = json.load(sys.stdin)
if data["posters"]:
    os.chown("/posters", 10001, 10001)
os.setgroups([])
os.setgid(10001)
os.setuid(10001)
os.umask(0o077)
if data["posters"]:
    os.symlink("/posters", "/config/overlays")
for name in ("config", "collections"):
    with open("/config/" + name + ".yml", "x") as f:
        json.dump(data[name], f)
os.environ.update(KOMETA_MHKEY=data["key"], KOMETA_MHTOKEN=data["token"])
process = subprocess.Popen([sys.executable, "-u", "/kometa.py", "--run", "--read-only-config",
                            "--config", "/config/config.yml"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
finished = failed = False
reason = 11
for line in process.stdout:
    if b"Finished Run" in line:
        finished = True
    if b"Error Summary" in line or b"Critical Summary" in line or b"Traceback (most recent call last)" in line:
        failed = True
    if b"TMDb Error" in line or b"Invalid API key" in line:
        reason = 12
    elif b"Plex Error" in line or b"Unauthorized" in line:
        reason = 13
sys.exit(reason if process.wait() or failed or not finished else 0)
"""


def documents(settings, title):
    definitions = {}
    for item in settings.collections:
        rule = item.rule
        order = "release"
        home = item.home
        if rule == "popular":
            builder = {"tmdb_trending_weekly": 50}
            order = "custom"
        elif rule == "new":
            builder = {
                "plex_search": {"all": {"added": settings.recentDays}, "sort_by": "added.desc"}
            }
            order = "custom"
        elif rule == "friday":
            builder = {
                "plex_search": {
                    "all": {"duration.lte": settings.maxMinutes},
                    "sort_by": "random",
                    "limit": 20,
                }
            }
            order = "custom"
            home = "weekly(friday)" if home else False
        elif rule == "atmos":
            builder = {
                "plex_all": True,
                "filters": [
                    {"audio_track_title.regex": "(?i)atmos"},
                    {"filepath.regex": "(?i)atmos"},
                ],
            }
        elif rule == "vision":
            builder = {
                "plex_search": {"all": {"resolution": "4k"}},
                "filters": {"has_dolby_vision": True},
            }
        elif rule == "imdb":
            builder = {"imdb_chart": "top_movies"}
            order = "custom"
        elif rule == "christmas":
            builder = {
                "tmdb_discover": {
                    "with_keywords": "207317",
                    "sort_by": "popularity.desc",
                    "limit": 250,
                }
            }
            home = "range(12/01-12/31)" if home else False
        else:
            builder = {"tmdb_movie": item.ids}
        definitions[item.name] = {
            **builder,
            "collection_order": order,
            "sync_mode": "sync",
            # Keep collection cards out of All Movies. Recommended and Home
            # are separate Plex hubs and share the rule's seasonal schedule.
            "collection_mode": "hide",
            "visible_library": home,
            "visible_home": home,
            "visible_shared": False,
            "ignore_blank_results": True,
        }
    library = {"library_name": title, "collection_files": [{"file": "/config/collections.yml"}]}
    if settings.posters:
        library["overlay_files"] = [{"default": "resolution"}, {"default": "audio_codec"}]
    config = {
        "libraries": {"Film": library},
        "plex": {"url": "http://127.0.0.1:32400", "token": "<<mhtoken>>"},
        "tmdb": {"apikey": "<<mhkey>>", "language": "da"},
        "settings": {"minimum_items": 1, "show_missing": False},
    }
    return {
        "config": config,
        "collections": {"collections": definitions},
        "posters": settings.posters,
    }


class Runner:
    def __init__(self, control):
        self.control = control

    async def cli(self, *args, data=None, timeout=6):
        if not self.control.socket:
            raise DomainError("runtime_unavailable", "Docker er ikke tilgængelig.", 503)
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "--host",
            f"unix://{self.control.socket}",
            *args,
            stdin=asyncio.subprocess.PIPE if data else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(timeout):
                await proc.communicate(json.dumps(data).encode() if data else None)
                return proc.returncode
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    async def installed(self):
        if await self.cli("image", "inspect", IMAGE) == 0:
            return True
        if await self.cli("version", "--format", "{{.Server.Version}}"):
            raise DomainError("runtime_unavailable", "Docker svarer ikke.", 503)
        return False

    async def stop(self, owner):
        for row in await self.control.docker("GET", "/containers/json"):
            if (
                (row.get("Labels") or {}).get(OWNER) == owner
                and row.get("Image") == IMAGE
                and "/mediahub-kometa" in row["Names"]
                and re.fullmatch("[a-f0-9]{64}", row["Id"])
            ):
                await self.control.docker("POST", f"/containers/{row['Id']}/stop?t=3")

    async def prepare(self):
        if not await self.installed() and await self.cli("pull", IMAGE, timeout=900):
            raise DomainError(
                "kometa_pull",
                "Kunne ikke hente Kometa. Kontrollér Docker Hub, internet og ledig plads.",
                503,
            )

    async def run(self, owner, container, data):
        if not re.fullmatch("[a-f0-9]{64}", container) or not re.fullmatch("[a-f0-9]{32}", owner):
            raise ValueError()
        mounts = []
        if data["posters"]:
            volume = f"mediahub-kometa-{owner}"
            if await self.cli("volume", "create", "--label", f"{OWNER}={owner}", volume):
                raise DomainError(
                    "kometa_volume", "Docker kunne ikke gemme de oprindelige plakater.", 409
                )
            info = await self.control.docker("GET", f"/volumes/{volume}")
            if (
                info.get("Driver") != "local"
                or info.get("Options")
                or (info.get("Labels") or {}).get(OWNER) != owner
            ):
                raise DomainError(
                    "kometa_volume", "Kunne ikke bekræfte ejerskab af plakatlageret.", 409
                )
            mounts = [
                "--mount",
                f"type=volume,source={volume},target=/posters,volume-nocopy",
                "--cap-add",
                "CHOWN",
            ]
        code = await self.cli(
            "run",
            "--rm",
            "-i",
            "--pull=never",
            "--name",
            "mediahub-kometa",
            "--label",
            f"{OWNER}={owner}",
            "--network",
            f"container:{container}",
            "--log-driver",
            "none",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "SETUID",
            "--cap-add",
            "SETGID",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "256",
            "--memory",
            "2g",
            "--tmpfs",
            "/config:rw,uid=10001,gid=10001,size=512m",
            "--env",
            "TZ=Europe/Copenhagen",
            "--env",
            "HOME=/config",
            *mounts,
            "--entrypoint",
            "/.venv/bin/python3",
            IMAGE,
            "-c",
            WORKER,
            data=data,
            timeout=10800,
        )
        if code:
            reason = {
                12: "Kontrollér TMDB-nøglen og forbindelsen til TMDB.",
                13: "Kontrollér forbindelsen til Plex og adgangen til filmbiblioteket.",
                125: "Docker kunne ikke starte Kometa. Kontrollér plads og eventuelle andre kørsler.",
            }
            raise DomainError(
                "kometa_failed",
                reason.get(
                    code,
                    "Kometa kunne ikke bekræfte alle samlinger. Kontrollér film-ID’er, Plex og TMDB.",
                ),
                409,
            )
