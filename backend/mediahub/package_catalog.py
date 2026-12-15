"""Independent, signed catalog for the host's supported optional app installers."""

import asyncio
import base64
import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.serialization import load_pem_public_key

from mediahub import __version__
from mediahub.errors import DomainError

URL = "https://raw.githubusercontent.com/miklas206/mediahub-app-releases/main/catalog-v1.json"
KEY = b"-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEAecGfD1y1sCS6XAinBoah72pMjhqPQUsbJS5Ed7jtpc4=\n-----END PUBLIC KEY-----\n"
BUNDLED = Path(__file__).with_name("package-catalog.json")
APPS = ("mediaupload", "video-downloader", "plex-gpu-transcoder")
LIMIT = 64 * 1024
INSTALLER = 1
FRESH = 15 * 60


def unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate catalog field")
        value[key] = item
    return value


def number(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:0|[1-9]\d{0,7})(?:\.(?:0|[1-9]\d{0,7})){2}", value, re.ASCII
    ):
        raise ValueError("Invalid version")
    return tuple(map(int, value.split(".")))


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def verify(payload, now, key=KEY):
    if not isinstance(payload, dict) or set(payload) != {
        "schema",
        "sequence",
        "publishedAt",
        "apps",
        "keyId",
        "signature",
    }:
        raise ValueError("Catalog schema")
    body = dict(payload)
    signature = base64.b64decode(body.pop("signature"), validate=True)
    if (
        len(signature) != 64
        or body["schema"] != "mediahub-packages/v1"
        or body["keyId"] != hashlib.sha256(key).hexdigest()[:16]
        or type(body["sequence"]) is not int
        or not 1 <= body["sequence"] <= 2**53 - 1
        or type(body["publishedAt"]) is not int
        or not 1 <= body["publishedAt"] <= now + 3600
        or not isinstance(body["apps"], list)
        or not 1 <= len(body["apps"]) <= 64
    ):
        raise ValueError("Catalog metadata")
    raw = canonical(body)
    load_pem_public_key(key).verify(signature, raw)
    seen = set()
    for entry in body["apps"]:
        if (
            not isinstance(entry, dict)
            or set(entry)
            != {"app", "version", "sha256", "sourceCommit", "minimumHub", "minimumInstaller"}
            or not re.fullmatch("[a-z][a-z0-9-]{0,62}", entry["app"])
            or entry["app"] in seen
            or not re.fullmatch("[0-9a-f]{40}", entry["sourceCommit"])
            or not re.fullmatch("[0-9a-f]{64}", entry["sha256"])
            or type(entry["minimumInstaller"]) is not int
            or not 1 <= entry["minimumInstaller"] <= 65535
        ):
            raise ValueError("Catalog entry")
        number(entry["minimumHub"])
        number(entry["version"])
        seen.add(entry["app"])
    return hashlib.sha256(raw).hexdigest()


def read(path, maximum):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > maximum:
        raise ValueError("Unsafe catalog file")
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def persist(path, value):
    if path.is_symlink() or path.parent.resolve() != path.parent:
        raise ValueError("Unsafe catalog cache")
    fd, temp = tempfile.mkstemp(prefix=".catalog-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(canonical(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


async def download():
    async with (
        asyncio.timeout(7),
        httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=5,
            headers={"Accept-Encoding": "identity", "Cache-Control": "no-cache"},
        ) as client,
        client.stream("GET", URL) as response,
    ):
        response.raise_for_status()
        if (
            response.status_code != 200
            or response.headers.get("content-encoding", "identity") != "identity"
        ):
            raise ValueError("Unexpected catalog encoding")
        raw = bytearray()
        async for part in response.aiter_raw(chunk_size=8192):
            raw.extend(part)
            if len(raw) > LIMIT:
                raise ValueError("Catalog too large")
        return json.loads(raw, object_pairs_hook=unique)


class PackageCatalog:
    def __init__(
        self, folder, *, download_catalog=download, bundled=BUNDLED, key=KEY, clock=time.time
    ):
        self.path = Path(folder).resolve() / "package-catalog-cache.json"
        self.key = key
        self.clock = clock
        self.download = download_catalog
        self.lock = asyncio.Lock()
        self.document = None
        self.digest = None
        self.verified_at = None
        self.checked_at = None
        self.source = "bundled"
        self.state = "bundled"
        self.floor = {}
        try:
            self.accept(read(bundled, LIMIT))
            self.floor = self.entries()
        except (ValueError, TypeError, KeyError, OSError, InvalidSignature, RecursionError):
            self.state = "rejected"
            return
        try:
            if self.path.is_file() or self.path.is_symlink():
                cache = read(self.path, 2 * LIMIT)
                verified = cache["verifiedAt"]
                if type(verified) is not int or not 1 <= verified <= self.clock() + 3600:
                    raise ValueError("Invalid cache timestamp")
                self.accept(cache["catalog"])
                self.verified_at = verified
                self.state = self.source = "cached"
        except (ValueError, TypeError, KeyError, OSError, InvalidSignature, RecursionError):
            self.state = "rejected"

    def entries(self):
        return {r["app"]: r for r in self.document["apps"]} if self.document else {}

    def accept(self, document, *, save=False):
        now = int(self.clock())
        digest = verify(document, now, self.key)
        if self.document:
            if (
                document["sequence"] < self.document["sequence"]
                or document["publishedAt"] < self.document["publishedAt"]
                or (document["sequence"] == self.document["sequence"] and digest != self.digest)
            ):
                raise ValueError("Catalog rollback or revision conflict")
            before = self.entries()
            for row in document["apps"]:
                for known in (self.floor.get(row["app"]), before.get(row["app"])):
                    if known and (
                        number(row["version"]) < number(known["version"])
                        or (row["version"] == known["version"] and row != known)
                    ):
                        raise ValueError("Package rollback or identity conflict")
        if save:
            persist(self.path, {"verifiedAt": now, "catalog": document})
            self.verified_at = now
            self.source = "github"
        self.digest = digest
        self.document = document

    async def refresh(self, force=False):
        async with self.lock:
            age = self.clock() - self.checked_at if self.checked_at else None
            if (
                not force
                and age is not None
                and 0 <= age < (FRESH if self.state == "online" else 60)
            ):
                return
            try:
                if not self.floor:
                    raise ValueError("Local trust baseline unavailable")
                self.accept(await self.download(), save=True)
                self.state = "online"
            except (TimeoutError, httpx.HTTPError):
                self.state = "offline"
            except OSError:
                self.state = "cache-error"
            except (InvalidSignature, ValueError, TypeError, KeyError, RecursionError):
                self.state = "rejected"
            if self.state != "online" and self.source == "github":
                self.source = "cached"
            self.checked_at = int(self.clock())

    def status(self, ready, installed=None):
        online = bool(
            self.state == "online"
            and self.verified_at
            and 0 <= self.clock() - self.verified_at < FRESH
        )
        document = self.document or {}
        rows = []
        for item in self.entries().values():
            app = item["app"]
            version = (installed or {}).get(app)
            reason = None
            if app not in APPS or item["minimumInstaller"] > INSTALLER:
                reason = "installer"
            elif number(item["minimumHub"]) > number(__version__):
                reason = "hub"
            elif version:
                try:
                    if number(version) > number(item["version"]):
                        reason = "downgrade"
                except ValueError:
                    reason = "installed-version"
            if not ready:
                reason = reason or "host"
            if not online:
                reason = reason or "unverified"
            rows.append({**item, "reason": reason, "eligible": not reason})
        return {
            "source": self.source,
            "state": self.state if self.state != "online" or online else "cached",
            "verifiedAt": self.verified_at,
            "checkedAt": self.checked_at,
            "publishedAt": document.get("publishedAt"),
            "sequence": document.get("sequence"),
            "keyId": document.get("keyId"),
            "digest": self.digest,
            "apps": rows,
            "hubVersion": __version__,
            "hostReady": ready,
        }

    async def approve(self, app, digest, ready, installed=None):
        if not ready or not self.digest or self.digest != digest:
            raise DomainError(
                "catalog_changed",
                "Refresh the package catalog and confirm this version again.",
                409,
            )
        await self.refresh(force=True)
        status = self.status(ready, installed)
        if status["state"] != "online":
            raise DomainError(
                "catalog_unverified",
                "A fresh signed package catalog is required before installation.",
                409,
            )
        if status["digest"] != digest:
            raise DomainError(
                "catalog_changed",
                "Refresh the package catalog and confirm this version again.",
                409,
            )
        if not any(row["app"] == app and row["eligible"] for row in status["apps"]):
            raise DomainError(
                "catalog_incompatible",
                "This package is not compatible with this installation.",
                409,
            )
        return digest
