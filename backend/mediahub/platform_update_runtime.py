"""Stage verified release bundles for the root-owned transactional host updater."""

import asyncio
import hashlib
import json
import os
import re
import shutil
import stat
import time
import uuid
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from packaging.version import Version
from pydantic import BaseModel, ConfigDict, Field, model_validator

from mediahub import __version__
from mediahub.errors import DomainError
from mediahub.platform_source import SHA, download_source, normalize_source
from mediahub.source_git import source_access

IMAGE = re.compile(r"^ghcr\.io/[a-z0-9_.-]+/[a-z0-9_.-]+@sha256:[a-f0-9]{64}$")
RUNNING = {"downloading", "staged", "building", "installing", "verifying", "rolling_back"}
MAINTENANCE_UNAVAILABLE = (
    "Safe system cleanup is being prepared automatically. Wait for app preparation to finish; "
    "if it fails, retry app preparation in Updates."
)

SOURCE_ASSETS = {"mediahub-source-release.json", "mediahub-source.tar.gz"}
IMAGE_ASSETS = {
    "mediahub-release.json",
    "mediahub-core-image.tar.gz",
    "mediahub-agent-image.tar.gz",
}


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Bundle(StrictModel):
    name: str = Field(pattern=r"^mediahub-(core|agent)-image\.tar\.gz$")
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class ReleaseManifest(StrictModel):
    schemaVersion: Literal[1] = 1
    version: str
    images: dict[str, str]
    bundles: dict[str, Bundle]
    updatePolicy: dict[str, bool]

    @model_validator(mode="after")
    def safe_release(self):
        if set(self.images) != {"core", "agent"} or set(self.bundles) != {"core", "agent"}:
            raise ValueError("Release must contain Core and Agent")
        if any(self.bundles[role].name != f"mediahub-{role}-image.tar.gz" for role in self.bundles):
            raise ValueError("Release bundle roles do not match their files")
        if not all(IMAGE.fullmatch(value) for value in self.images.values()):
            raise ValueError("Release image is not immutable")
        if self.updatePolicy != {
            "transactional": True,
            "rollbackRequired": True,
            "mediaIsOutOfScope": True,
        }:
            raise ValueError("Release policy is unsafe")
        Version(self.version)
        return self


class SourceBundle(StrictModel):
    name: Literal["mediahub-source.tar.gz"]
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    repository: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    commit: str = Field(pattern=r"^[a-f0-9]{40}$")


class SourceManifest(StrictModel):
    schemaVersion: Literal[2, 3]
    version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")
    source: SourceBundle
    updatePolicy: dict[str, bool]

    @model_validator(mode="after")
    def safe_release(self):
        if self.updatePolicy != {
            "transactional": True,
            "rollbackRequired": True,
            "mediaIsOutOfScope": True,
        }:
            raise ValueError("Release policy is unsafe")
        return self


class ReviewItem(StrictModel):
    id: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    component: Literal["core", "agent", "vpn-relay", "vpn-gateway"]
    sourceFingerprint: str = Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")
    tags: list[
        Annotated[
            str,
            Field(
                pattern=r"^mediahub-(?:(?:core|agent):source-[0-9]+\.[0-9]+\.[0-9]+-[a-f0-9]{12}|(?:vpn-relay|web-gateway):(?:1|[a-f0-9]{16}))$",
                max_length=128,
            ),
        ]
    ] = Field(min_length=1, max_length=1)
    references: list[
        Annotated[
            str,
            Field(
                pattern=r"^(?:no-ledger|compose|current|previous|rollback(?::[a-f0-9]{32}(?:-attempt-[0-9]{1,3})?)?|(?:running|paused|stopped|container):[a-f0-9]{12})$"
            ),
        ]
    ] = Field(max_length=128)


class MaintenanceReview(StrictModel):
    checkedAt: int = Field(strict=True, ge=1)
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    images: list[ReviewItem] = Field(max_length=128)
    hasHelperLedger: bool = Field(strict=True)
    stagingCount: int = Field(strict=True, ge=0)
    packageCount: int = Field(strict=True, ge=0)
    cacheBytes: int = Field(strict=True, ge=0)


class PlatformUpdateRuntime:
    def __init__(self, services):
        self.services = services
        self.root = services.config.platform_update_spool
        self.task = None

    def _available_root(self):
        if self.root is None:
            return None
        root = self.root
        try:
            details = root.lstat()
        except OSError:
            return None
        if (
            not stat.S_ISDIR(details.st_mode)
            or root.is_symlink()
            or details.st_uid != os.geteuid()
            or details.st_mode & 0o022
        ):
            return None
        return root

    @property
    def available(self):
        return self._available_root() is not None

    @property
    def source_available(self):
        return self._host_capability("sourceBuild")

    @property
    def fast_available(self):
        return self.source_available and self._host_capability("automaticFastUpdate")

    def _host_capability(self, name):
        if not self.available:
            return False
        try:
            path = self.root / "host-capabilities.json"
            details = path.lstat()
            if (
                not stat.S_ISREG(details.st_mode)
                or path.is_symlink()
                or details.st_size > 4096
                or details.st_uid != 0
                or details.st_mode & 0o022
            ):
                return False
            return json.loads(path.read_text())[name] is True
        except (OSError, ValueError, KeyError, TypeError):
            return False

    @property
    def commit_available(self):
        return self.source_available and self._host_capability("mainBranchUpdates")

    def installed_source(self):
        if self.root is None:
            return {}
        try:
            path = self.root / "installed-source.json"
            details = path.lstat()
            if (
                not stat.S_ISREG(details.st_mode)
                or path.is_symlink()
                or details.st_size > 4096
                or details.st_uid != 0
                or details.st_mode & 0o022
            ):
                return {}
            value = json.loads(path.read_text())
            if not SHA.fullmatch(value.get("commit", "")):
                return {}
            return value
        except (OSError, ValueError, TypeError, AttributeError):
            return {}

    def ready(self, release):
        if release.get("sourceChannel") == "main":
            return bool(
                self.available
                and self.commit_available
                and release.get("updateAvailable")
                and SHA.fullmatch(release.get("latestCommit") or "")
            )
        names = set(release.get("assets") or {})
        return bool(
            self.available
            and release.get("updateAvailable")
            and (names == IMAGE_ASSETS or (names == SOURCE_ASSETS and self.source_available))
        )

    def _status_path(self):
        return self.root / "status.json"

    def _staging_root(self):
        """Return a private Core-owned staging directory or fail with a useful error.

        The host updater runs as root while Core deliberately runs as uid 10001.
        A root-owned staging directory would otherwise surface as an opaque
        PermissionError after the user starts an update.
        """
        root = self.root / "staging"
        try:
            root.mkdir(mode=0o700)
        except FileExistsError:
            pass
        except PermissionError:
            raise DomainError(
                "platform_update_storage",
                "Update staging storage is not writable by MediaHub",
                500,
            ) from None
        try:
            details = root.lstat()
        except OSError:
            raise DomainError(
                "platform_update_storage",
                "Update staging storage is unavailable",
                500,
            ) from None
        posix_metadata_invalid = os.name != "nt" and (
            details.st_uid != os.geteuid() or details.st_mode & 0o077
        )
        if not stat.S_ISDIR(details.st_mode) or root.is_symlink() or posix_metadata_invalid:
            raise DomainError(
                "platform_update_storage",
                "Update staging storage has invalid ownership or permissions",
                500,
            )
        return root

    def status(self):
        root = self._available_root()
        if root is None:
            return {
                "enabled": False,
                "state": "unavailable",
                "progress": 0,
                "message": "The transactional host updater is not installed",
                "steps": [],
            }
        path = self._status_path()
        if not path.exists():
            return {
                "enabled": True,
                "state": "idle",
                "progress": 0,
                "message": "Ready for a verified release",
                "steps": [],
            }
        try:
            if path.is_symlink() or path.stat().st_size > 65536:
                raise ValueError()
            value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError()
            operation = str(value.get("operationId") or "")
            if (
                value.get("state") == "downloading"
                and operation
                and re.fullmatch(r"[a-f0-9]{32}", operation)
                and (self.task is None or self.task.done())
                and not (self.root / "request.json").exists()
                and not (self.root / f"running-{operation}.json").exists()
            ):
                steps = list(value.get("steps") or [])[:10]
                for step in steps:
                    if isinstance(step, dict) and step.get("state") == "running":
                        step["state"] = "error"
                self._write_status(
                    "failed",
                    100,
                    "Core restarted before the download completed; no host update was started. "
                    "Check for updates and retry.",
                    operation,
                    str(value.get("toVersion") or __version__),
                    steps,
                )
                value = json.loads(path.read_text(encoding="utf-8"))
            return {
                "enabled": True,
                "state": str(value.get("state") or "unknown")[:32],
                "progress": max(0, min(100, int(value.get("progress") or 0))),
                "message": str(value.get("message") or "Update state unavailable")[:300],
                "fromVersion": str(value.get("fromVersion") or "")[:64] or None,
                "toVersion": str(value.get("toVersion") or "")[:64] or None,
                "operationId": str(value.get("operationId") or "")[:64] or None,
                "steps": list(value.get("steps") or [])[:10],
                "updatedAt": value.get("updatedAt"),
                "attempt": max(1, min(3, int(value.get("attempt") or 1))),
                "maxAttempts": max(1, min(3, int(value.get("maxAttempts") or 1))),
                "updateMode": value.get("updateMode")
                if value.get("updateMode") in ("fast", "full")
                else None,
                "updateReason": str(value.get("updateReason") or "")[:300] or None,
                "changedServices": [
                    role for role in ("core", "agent") if role in value.get("changedServices", [])
                ]
                if isinstance(value.get("changedServices"), list)
                else [],
                "logs": [
                    line[:240] for line in value.get("logs", [])[-40:] if isinstance(line, str)
                ]
                if isinstance(value.get("logs"), list)
                else [],
            }
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return {
                "enabled": True,
                "state": "invalid",
                "progress": 0,
                "message": "Update state could not be validated",
                "steps": [],
            }

    def _write_status(self, state, progress, message, operation, target, steps):
        payload = {
            "schemaVersion": 1,
            "state": state,
            "progress": progress,
            "message": message,
            "operationId": operation,
            "fromVersion": __version__,
            "toVersion": target,
            "steps": steps,
            "updatedAt": time.time(),
        }
        temporary = self.root / (".status-" + uuid.uuid4().hex)
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self._status_path())

    @staticmethod
    def _redirect_url(value):
        parsed = urlsplit(value)
        allowed = {
            "release-assets.githubusercontent.com",
            "objects.githubusercontent.com",
            "github-releases.githubusercontent.com",
        }
        if (
            parsed.scheme != "https"
            or parsed.hostname not in allowed
            or parsed.username
            or parsed.password
            or parsed.fragment
        ):
            raise DomainError(
                "release_redirect_rejected", "GitHub asset redirect was rejected", 502
            )
        return value

    async def _download(self, client, asset, destination, token):
        headers = {
            "Accept": "application/octet-stream",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": f"MediaHub/{__version__}",
        }
        if token:
            headers["Authorization"] = "Bearer " + token
        expected = int(asset["size"])
        if expected > 2 * 1024**3:
            raise DomainError(
                "release_size_mismatch", "Release asset size verification failed", 502
            )
        temporary = destination.parent / ("." + destination.name + "-" + uuid.uuid4().hex)
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        digest = hashlib.sha256()
        written = 0

        async def receive(url, request_headers, allow_redirect):
            nonlocal written
            async with client.stream("GET", url, headers=request_headers) as response:
                if response.status_code in {301, 302, 303, 307, 308} and allow_redirect:
                    return self._redirect_url(response.headers.get("location", ""))
                if response.status_code != 200:
                    raise DomainError(
                        "release_download_failed", "A verified release asset was unavailable", 503
                    )
                length = response.headers.get("content-length")
                if length and int(length) != expected:
                    raise DomainError(
                        "release_size_mismatch", "Release asset size verification failed", 502
                    )
                with os.fdopen(fd, "wb", closefd=False) as stream:
                    async for block in response.aiter_bytes(1024 * 1024):
                        written += len(block)
                        if written > expected:
                            raise DomainError(
                                "release_size_mismatch",
                                "Release asset size verification failed",
                                502,
                            )
                        digest.update(block)
                        stream.write(block)
                    stream.flush()
                    os.fsync(stream.fileno())
                return None

        try:
            redirect = await receive(asset["apiUrl"], headers, True)
            if redirect:
                redirect_headers = {"User-Agent": headers["User-Agent"]}
                second = await receive(redirect, redirect_headers, False)
                if second:
                    raise DomainError(
                        "release_redirect_rejected", "Nested asset redirect was rejected", 502
                    )
            os.close(fd)
            if written != expected:
                raise DomainError(
                    "release_size_mismatch", "Release asset size verification failed", 502
                )
            value = digest.hexdigest()
            if "sha256:" + value != asset["digest"]:
                raise DomainError(
                    "release_digest_mismatch", "Release asset digest verification failed", 502
                )
            os.replace(temporary, destination)
            return value
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            temporary.unlink(missing_ok=True)
            raise

    @staticmethod
    def _submit_request(temporary, destination):
        # The same spool accepts app installs, storage setup and platform updates.
        # Publish one complete request, without overwriting a concurrent submission.
        try:
            os.link(temporary, destination)
        except FileExistsError:
            raise DomainError(
                "platform_update_busy", "Host updater already has a request", 409
            ) from None
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _queued_maintenance(request):
        return {
            "state": "queued",
            "operationId": request["operationId"],
            "kind": "cleanup" if request["action"] == "maintenance" else "preview",
            "message": "Waiting for the host to run maintenance.",
        }

    def maintenance_status(self):
        if not all(
            self._host_capability(key)
            for key in ("maintenance", "ownedHelperCleanup", "cacheCleanup", "maintenanceReview")
        ):
            return {
                "state": "unavailable",
                "message": MAINTENANCE_UNAVAILABLE,
            }
        # Only the host writes operation results. Until it accepts the request,
        # show its pending state without replacing a previous review or a newer result.
        pending = self.root / "request.json"
        try:
            if not pending.is_symlink() and pending.is_file() and pending.stat().st_size <= 1024:
                request = json.loads(pending.read_text())
                if (
                    isinstance(request, dict)
                    and request.get("action") in ("maintenance-preview", "maintenance")
                    and re.fullmatch(r"[a-f0-9]{32}", str(request.get("operationId", "")))
                ):
                    return self._queued_maintenance(request)
        except (OSError, ValueError):
            pass
        path = self.root / "maintenance-status.json"
        if not path.exists():
            return {"state": "idle", "message": "Ready for maintenance."}
        try:
            if path.is_symlink() or path.stat().st_size > 262144:
                raise ValueError()
            value = json.loads(path.read_text())
            report = {
                "state": str(value["state"])[:32],
                "message": str(value["message"])[:400],
                "operationId": str(value.get("operationId", ""))[:32],
                "freeBytes": max(0, int(value.get("freeBytes", 0))),
                "reclaimedBytes": max(0, value["reclaimedBytes"])
                if type(value.get("reclaimedBytes")) is int
                else None,
            }
            for key in ["freeBytesBefore", "freeBytesChange"]:
                if type(value.get(key)) is int:
                    report[key] = value[key]
            if value.get("kind") in ("preview", "cleanup"):
                report["kind"] = value["kind"]
            if report["state"] == "review":
                report["review"] = MaintenanceReview.model_validate(value["review"]).model_dump()
            cleanup = value.get("helperCleanup")
            if isinstance(cleanup, dict):
                planned = cleanup.get("planned", [])
                removed = cleanup.get("removedImageIds", [])
                report["helperCleanup"] = {
                    "planned": [
                        {
                            "id": row["id"],
                            "tags": [str(tag)[:128] for tag in row.get("tags", [])[:1]],
                            "component": row.get("component"),
                        }
                        for row in planned[:100]
                        if isinstance(row, dict)
                        and re.fullmatch(r"sha256:[a-f0-9]{64}", str(row.get("id", "")))
                        and row.get("component") in {"vpn-gateway", "vpn-relay"}
                    ],
                    "removedImageIds": [
                        item
                        for item in removed[:100]
                        if isinstance(item, str) and re.fullmatch(r"sha256:[a-f0-9]{64}", item)
                    ],
                }
            return report
        except (OSError, ValueError, KeyError, TypeError):
            return {"state": "invalid", "message": "Maintenance status could not be read."}

    def start_maintenance(self, revision=None, checked_at=None):
        if not all(
            self._host_capability(key)
            for key in ("maintenance", "ownedHelperCleanup", "cacheCleanup", "maintenanceReview")
        ):
            raise DomainError("maintenance_unavailable", MAINTENANCE_UNAVAILABLE, 409)
        if (
            self.status()["state"] in RUNNING
            or (self.task and not self.task.done())
            or self.maintenance_status()["state"] in {"queued", "running"}
            or (self.root / "request.json").exists()
        ):
            raise DomainError(
                "maintenance_busy", "An update or maintenance operation is already running.", 409
            )
        operation = uuid.uuid4().hex
        request = {"action": "maintenance-preview", "operationId": operation}
        if revision is not None:
            current = self.maintenance_status()
            review = current.get("review", {})
            if (
                current.get("state") != "review"
                or review.get("revision") != revision
                or type(checked_at) is not int
                or review.get("checkedAt") != checked_at
                or not 0 <= time.time() - checked_at <= 600
            ):
                raise DomainError(
                    "maintenance_expired", "Cleanup review expired. Preview it again.", 409
                )
            if (
                not review["stagingCount"]
                and not review["packageCount"]
                and all(item["references"] for item in review["images"])
            ):
                raise DomainError("maintenance_empty", "Nothing is eligible for cleanup.", 409)
            request.update(action="maintenance", revision=revision, checkedAt=checked_at)
        temporary = self.root / (".maintenance-" + operation)
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(request, stream)
            stream.flush()
            os.fsync(stream.fileno())
        self._submit_request(temporary, self.root / "request.json")
        return self._queued_maintenance(request)

    async def install(self, release):
        root = self._available_root()
        if root is None:
            raise DomainError("platform_updater_unavailable", "Host updater is not installed", 409)
        current = self.status()
        if (
            current["state"] in RUNNING
            or (self.task and not self.task.done())
            or self.maintenance_status()["state"] in {"queued", "running"}
            or (root / "request.json").exists()
        ):
            raise DomainError("platform_update_busy", "A platform update is already running", 409)
        if not release.get("updateAvailable"):
            raise DomainError("platform_update_not_needed", "MediaHub is already up to date", 409)
        assets = release.get("assets") or {}
        commit_mode = release.get("sourceChannel") == "main"
        if commit_mode and not self.commit_available:
            raise DomainError(
                "platform_commit_bootstrap_required",
                "Refresh the host updater once to enable main-branch updates.",
                409,
            )
        source_mode = commit_mode or set(assets) == SOURCE_ASSETS
        if not commit_mode and set(assets) not in (SOURCE_ASSETS, IMAGE_ASSETS):
            raise DomainError("platform_release_incomplete", "Release assets are incomplete", 409)
        if source_mode and not self.source_available:
            raise DomainError(
                "platform_source_bootstrap_required",
                "The host updater needs source-build support before this update",
                409,
            )
        if source_mode:
            free = shutil.disk_usage(root).free
            if free < 8 * 1024**3:
                raise DomainError(
                    "platform_update_disk_space",
                    f"Not enough system disk space: {free / 1024**3:.2f} GiB free; "
                    "at least 8 GiB required to build the update. Free unused Docker build "
                    "cache or expand the system disk. No update was started.",
                    409,
                )
        operation = uuid.uuid4().hex
        target = str(release["latestVersion"])
        steps = [
            {
                "id": "download",
                "label": "Download verified source" if source_mode else "Download verified release",
                "state": "running",
            },
            {"id": "backup", "label": "Back up configuration", "state": "pending"},
            {"id": "replace", "label": "Replace Core and Agent", "state": "pending"},
            {"id": "verify", "label": "Verify health or roll back", "state": "pending"},
        ]
        if source_mode:
            steps.insert(1, {"id": "build", "label": "Build on this server", "state": "pending"})
        self._write_status(
            "downloading", 5, "Downloading verified release assets", operation, target, steps
        )
        self.task = asyncio.create_task(
            self._stage(
                operation,
                target,
                assets,
                steps,
                release.get("repository"),
                release.get("latestCommit") if commit_mode else None,
                release.get("installedCommit"),
            )
        )
        return self.status()

    async def _stage(
        self, operation, target, assets, steps, repository=None, commit=None, from_commit=None
    ):
        stage = self.root / "staging" / operation
        try:
            self._staging_root()
            stage.mkdir(mode=0o700)
            source_mode = commit is not None or set(assets) == SOURCE_ASSETS
            manifest_name = (
                "mediahub-source-release.json" if source_mode else "mediahub-release.json"
            )
            required = (
                3 * 1024**3
                if commit is not None
                else sum(int(asset["size"]) for asset in assets.values()) + 1024**3
            )
            if shutil.disk_usage(self.root).free < required:
                raise DomainError(
                    "platform_update_space",
                    "Insufficient system space for update and rollback",
                    507,
                )
            token = self.services.release_credentials.token()
            timeout = httpx.Timeout(connect=10, read=180, write=30, pool=10)
            async with httpx.AsyncClient(
                timeout=timeout, follow_redirects=False, trust_env=False
            ) as client:
                if commit is not None:
                    raw_archive = stage / "github-source.tar.gz"
                    await download_source(
                        client,
                        repository,
                        commit,
                        raw_archive,
                        token,
                        source_access=source_access(self.services.config),
                    )
                    digest = await asyncio.to_thread(
                        normalize_source, raw_archive, stage / "mediahub-source.tar.gz"
                    )
                    raw_archive.unlink()
                    manifest = SourceManifest.model_validate(
                        {
                            "schemaVersion": 3,
                            "version": target,
                            "source": {
                                "name": "mediahub-source.tar.gz",
                                "sha256": digest,
                                "repository": repository,
                                "commit": commit,
                            },
                            "updatePolicy": {
                                "transactional": True,
                                "rollbackRequired": True,
                                "mediaIsOutOfScope": True,
                            },
                        }
                    )
                    if Version(target) < Version(__version__) or commit == from_commit:
                        raise DomainError(
                            "platform_source_invalid",
                            "Source is already installed or has an older version",
                            409,
                        )
                    raw = manifest.model_dump_json().encode()
                    (stage / manifest_name).write_bytes(raw)
                    manifest_digest = hashlib.sha256(raw).hexdigest()
                else:
                    manifest_digest = await self._download(
                        client,
                        assets[manifest_name],
                        stage / manifest_name,
                        token,
                    )
                    raw = (stage / manifest_name).read_bytes()
                    if len(raw) > 1024 * 1024:
                        raise DomainError(
                            "platform_manifest_invalid", "Release manifest is invalid", 502
                        )
                    manifest = (
                        SourceManifest if source_mode else ReleaseManifest
                    ).model_validate_json(raw)
                    if source_mode and manifest.source.repository != repository:
                        raise DomainError(
                            "platform_source_repository",
                            "Source repository does not match configured GitHub repository",
                            502,
                        )
                    if Version(manifest.version) != Version(target) or Version(target) <= Version(
                        __version__
                    ):
                        raise DomainError(
                            "platform_manifest_invalid", "Release version is invalid", 502
                        )
                    for index, role in enumerate(
                        ("source",) if source_mode else ("core", "agent"), start=1
                    ):
                        bundle = manifest.source if source_mode else manifest.bundles[role]
                        asset = assets[bundle.name]
                        digest = await self._download(client, asset, stage / bundle.name, token)
                        if digest != bundle.sha256:
                            raise DomainError(
                                "platform_bundle_mismatch",
                                "Release bundle verification failed",
                                502,
                            )
                        self._write_status(
                            "downloading",
                            15 + index * 20,
                            f"Verified {role} update bundle",
                            operation,
                            target,
                            steps,
                        )
            request = {
                "schemaVersion": 3 if commit is not None else 2 if source_mode else 1,
                "operationId": operation,
                "fromVersion": __version__,
                "toVersion": target,
                "stage": f"staging/{operation}",
                "manifestSha256": manifest_digest,
            }
            if commit is not None:
                request["fromCommit"] = from_commit
            request_path = self.root / "request.json"
            if request_path.exists():
                raise DomainError("platform_update_busy", "Host updater already has a request", 409)
            temporary = self.root / (".request-" + operation)
            fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(request, stream)
                stream.flush()
                os.fsync(stream.fileno())
            steps[0]["state"] = "complete"
            steps[1]["state"] = "running"
            self._write_status(
                "staged",
                60,
                "Release verified; waiting for the host updater",
                operation,
                target,
                steps,
            )
            self._submit_request(temporary, request_path)
        except Exception as error:
            shutil.rmtree(stage, ignore_errors=True)
            if isinstance(error, DomainError):
                message = error.message
            elif isinstance(error, PermissionError):
                message = "Update staging storage is not writable by MediaHub"
            else:
                message = "Release staging failed"
            steps[0]["state"] = "error"
            self._write_status("failed", 100, message, operation, target, steps)
