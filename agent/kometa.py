"""One encrypted plan per managed Plex host. No writes on discovery or upgrade."""

import asyncio
import contextlib
import json
import re
import secrets
from datetime import datetime
from zoneinfo import ZoneInfo

from mediahub.apps.kometa import KometaSettings
from mediahub.errors import DomainError
from mediahub.secret_store import SecretStore

from agent.kometa_runner import Runner, documents
from agent.nas_storage import app_storage_guard


def now():
    return datetime.now(ZoneInfo("Europe/Copenhagen"))


class Kometa:
    def __init__(self, media, root):
        self.media = media
        self.root = root
        self.store = SecretStore(root.resolve() / "kometa")
        self.runner = Runner(media.control)
        self.lock = asyncio.Lock()
        self.task = None
        self.phase = None

    def read(self):
        if not (self.store.directory / "plan.sealed").exists():
            return {}
        return json.loads(self.store.get("plan"))

    def write(self, plan):
        save = self.store.replace if self.read() else self.store.put
        save("plan", json.dumps(plan).encode())

    async def libraries(self):
        policy = await self.media.policy()
        control = self.media.control
        identity = await control.plex_get(policy, "/identity")
        machine = identity.get("machineIdentifier")
        if not machine:
            raise DomainError("plex_identity", "Plex-serveren kunne ikke identificeres.", 409)
        sections = await control.plex_get(policy, "/library/sections")
        movies = [s for s in sections.findall("Directory") if s.get("type") == "movie"]
        libraries = {}
        for section in movies:
            name = section.get("title", "")
            key = section.get("key", "")
            if not name or "<<" in name or not re.fullmatch("[1-9][0-9]{0,9}", key):
                continue
            if sum(s.get("title") == name for s in sections.findall("Directory")) > 1:
                continue
            libraries[key] = {
                "title": name,
                "binding": [policy.installationId, machine, key, section.get("uuid"), name],
            }
        return policy, libraries

    @staticmethod
    def select(libraries, key):
        if key not in libraries:
            raise DomainError(
                "kometa_library", "Vælg et tilgængeligt filmbibliotek med et entydigt navn.", 409
            )
        return libraries[key]

    async def status(self):
        plan = self.read()
        issue = None
        plex_pass = None
        try:
            policy, libraries = await self.libraries()
            # Hub preferences may be saved even when Plex does not serve the rows.
            with contextlib.suppress(DomainError, TimeoutError):
                async with asyncio.timeout(2):
                    server = await self.media.control.plex_get(policy, "/")
                    plex_pass = {"1": True, "0": False}.get(server.get("myPlexSubscription"))
            if not libraries:
                issue = "Opret et Plex-filmbibliotek med et entydigt navn."
            elif plan and plan["binding"] not in [lib["binding"] for lib in libraries.values()]:
                issue = "Plex-serveren eller biblioteket er ændret. Nulstil opsætningen før en ny kørsel."
        except DomainError:
            libraries = {}
            issue = (
                "Start Plex og forbind serveren til din Plex-konto for at hente filmbiblioteker."
            )
        try:
            installed = await self.runner.installed()
        except (OSError, TimeoutError, DomainError):
            installed = None
            issue = "Kontrollér Docker-adgangen på Plex-værten."
        return {
            "libraries": [{"id": key, "title": lib["title"]} for key, lib in libraries.items()],
            "settings": plan.get("settings"),
            "last": plan.get("last"),
            "phase": self.phase,
            "installed": installed,
            "plexPass": plex_pass,
            "issue": issue,
        }

    async def command(self, body):
        async with self.lock:
            plan = self.read()
            if body.action == "stop":
                await self.cancel()
            elif self.task and not self.task.done():
                raise DomainError("kometa_busy", "Vent på Kometa eller stop kørslen.", 409)
            elif body.action == "forget":
                if plan:
                    self.store.delete("plan")
            elif body.action == "save":
                _, libraries = await self.libraries()
                binding = self.select(libraries, body.settings.library)["binding"]
                if plan and plan["binding"] != binding:
                    raise DomainError(
                        "kometa_rebind", "Nulstil først opsætningen for at skifte bibliotek.", 409
                    )
                key = body.key.get_secret_value() if body.key else plan.get("key")
                if not key:
                    raise DomainError("kometa_key", "Angiv en TMDB API-nøgle (v3).", 422)
                plan.update(settings=body.settings.model_dump(), key=key, binding=binding)
                plan.setdefault("owner", secrets.token_hex(16))
                self.write(plan)
            elif body.action == "run":
                self.start(plan)
        return {"accepted": True}

    def start(self, plan):
        if not plan:
            raise DomainError("kometa_setup", "Gem opsætningen først.", 409)
        plan["last"] = {"started": now().isoformat(), "state": "running"}
        self.write(plan)
        self.phase = "Kontrollerer Plex"
        self.task = asyncio.create_task(self.execute(plan))

    async def target(self, plan, settings):
        policy, libraries = await self.libraries()
        library = self.select(libraries, settings.library)
        if library["binding"] != plan["binding"]:
            raise DomainError(
                "kometa_library", "Server eller bibliotek er ændret. Kontrollér opsætningen.", 409
            )
        return policy, library["title"]

    async def execute(self, plan):
        last = plan["last"]
        try:
            with app_storage_guard(self.root):
                settings = KometaSettings.model_validate(plan["settings"])
                await self.target(plan, settings)
                self.phase = "Klargør Kometa"
                await self.runner.prepare()
                policy, title = await self.target(plan, settings)
                control = self.media.control
                _, token = await control.plex_connection(policy)
                container = await control.inspect(policy)
                if not token or container.get("HostConfig", {}).get("NetworkMode") == "host":
                    raise DomainError(
                        "kometa_network",
                        "Plex kræver en tilknyttet konto og et isoleret Docker-netværk.",
                        409,
                    )
                self.phase = (
                    "Opdaterer samlinger og plakater" if settings.posters else "Opdaterer samlinger"
                )
                await self.runner.run(
                    plan["owner"],
                    container["Id"],
                    {**documents(settings, title), "token": token, "key": plan["key"]},
                )
                last.update(state="done", message="Kometa er færdig.")
        except asyncio.CancelledError:
            last.update(
                state="stopped",
                message="Kørslen blev stoppet. Nogle samlinger kan allerede være opdateret.",
            )
            raise
        except DomainError as exc:
            last.update(state="error", message=exc.message)
        except Exception:
            last.update(
                state="error",
                message="Kørslen blev afbrudt. Kontrollér Docker, netværk og ledig plads.",
            )
        finally:
            if last["state"] != "done":
                with contextlib.suppress(DomainError, TimeoutError):
                    await self.runner.stop(plan["owner"])
            last["finished"] = now().isoformat()
            self.phase = None
            self.write(plan)

    async def cancel(self):
        if self.task and not self.task.done():
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
            self.phase = None
            # A stop can arrive before the first coroutine turn.
            plan = self.read()
            if plan.get("last", {}).get("state") == "running":
                plan["last"].update(
                    state="stopped", message="Kometa blev stoppet.", finished=now().isoformat()
                )
                self.write(plan)

    async def tick(self, current):
        async with self.lock:
            if self.task and not self.task.done():
                return
            plan = self.read()
            if not plan:
                return
            last = plan.get("last", {})
            if last.get("state") == "running":
                await self.runner.stop(plan["owner"])
                last.update(
                    state="error",
                    message="Agenten blev genstartet under sidste kørsel.",
                    finished=current.isoformat(),
                )
                self.write(plan)
            settings = plan["settings"]
            if (
                settings["daily"]
                and current.hour == settings["hour"]
                and last.get("started", "")[:10] != current.date().isoformat()
            ):
                self.start(plan)

    async def monitor(self):
        while True:
            with contextlib.suppress(DomainError, OSError, ValueError, TimeoutError):
                with app_storage_guard(self.root):
                    await self.tick(now())
            await asyncio.sleep(45)
