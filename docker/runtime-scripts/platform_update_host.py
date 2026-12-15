#!/usr/bin/env python3
"""Root-owned transactional MediaHub source/image updater.

The host helper consumes only Core-staged, digest-verified release
bundles. It never receives a GitHub token and never traverses media mounts.
Docker/BuildKit need outbound access to fetch base images and dependencies.
"""

import argparse
import contextlib
import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import traceback
import uuid
from pathlib import Path, PurePosixPath

try:
    import fcntl
except ImportError:  # pragma: no cover - the host updater runs only on Linux
    fcntl = None

IMAGE = re.compile(r"^ghcr\.io/[a-z0-9_.-]+/[a-z0-9_.-]+@sha256:[a-f0-9]{64}$")
VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
ID = re.compile(r"^[a-f0-9]{32}$")
MAX_BUNDLE = 2 * 1024**3
APT_ARCHIVES = Path("/var/cache/apt/archives")
CLEANUP_DROPIN = Path("/etc/systemd/system/mediahub-platform-update.service.d")

LOADED_IMAGE = re.compile(r"^sha256:[a-f0-9]{64}$")


class BuildSpaceError(ValueError):
    """Safe numeric diagnostic; never expose arbitrary exception text."""

    def __init__(self, free):
        super().__init__(
            f"Not enough system disk space to build the update: {free / 1024**3:.2f} GiB free; "
            "at least 8 GiB required. Free unused Docker build cache or expand the system disk. "
            "Running services were not changed."
        )


class HealthVerificationError(ValueError):
    """A bounded health probe failed; retry only after verified rollback."""


class InstalledVersionError(ValueError):
    """Fixed diagnostic for the known stale runtime-version update rejection."""

    def __init__(self):
        super().__init__(
            "Installed version does not match the update request. "
            "Running services were not changed. Refresh the host updater from a reviewed "
            "MediaHub checkout using scripts/enable_source_updates.py --root /opt/mediahub "
            "--refresh-helper, then check for updates again."
        )


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def version_key(value):
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise ValueError("Invalid update version")
    return tuple(map(int, value.split(".")))


class HostUpdater:
    def __init__(self, root, runner=None, sleeper=time.sleep):
        self.root = Path(root)
        self.updates = self.root / "updates"
        self.backups = self.root / "update-backups"
        self.compose = self.root / "compose.json"
        self.policy = self.root / "update-policy.json"
        self.installed_version = self.root / "installed-version"
        self.runner = runner or self._run
        self.sleep = sleeper
        self.operation = None
        self.target = None
        self.steps = []
        self.changed_roles = ("core", "agent")
        self.pending_build_cache = None
        self.log_lines = []
        self.last_status = None
        self.private_log_block = False
        self.update_mode = None
        self.update_reason = None
        self.attempt = 1
        self.max_attempts = 3

    def _embedded(self):
        compose = self._read_json(self.compose, 2 * 1024 * 1024)
        return (
            compose.get("name") == "mediahub-platform"
            and "agent" not in compose.get("services", {})
            and compose.get("services", {})
            .get("core", {})
            .get("environment", {})
            .get("MEDIAHUB_RUNTIME_MODE")
            == "embedded"
        )

    @staticmethod
    def _run(args, capture=True, on_output=None):
        if args[:3] in (["docker", "builder", "prune"], ["docker", "buildx", "prune"]):
            raise ValueError("Unscoped build cache cleanup is not supported")
        source_build = args[:2] == ["docker", "build"]
        environment = None
        if source_build:
            # BuildKit needs writable client state even with ProtectHome enabled.
            # Do not inherit host registry credentials or pass GitHub tokens.
            config = Path(args[-1]).parent / "docker-client"
            config.mkdir(mode=0o700, exist_ok=True)
            environment = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(config),
                "DOCKER_CONFIG": str(config),
                "BUILDX_CONFIG": str(config / "buildx"),
                "DOCKER_HOST": "unix:///var/run/docker.sock",
            }
        if source_build and on_output:
            return HostUpdater._stream_build(args, environment, on_output)
        return HostUpdater._run_command(args, capture, environment)

    @staticmethod
    def _run_command(args, capture, environment):
        timeout = 1800 if args[:2] == ["docker", "build"] else 600
        if args[:4] == ["systemd-run", "--quiet", "--wait", "--collect"] and args[4].startswith(
            "--unit=mediahub-app-package-"
        ):
            timeout = 3000
        result = subprocess.run(
            args,
            check=True,
            text=True,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.PIPE if capture else subprocess.DEVNULL,
            timeout=timeout,
            env=environment,
        )
        output = result.stdout or ""
        # Inventory grows with retained app builds; keep other command limits narrow.
        limit = 8 * 1024**2 if args[:3] == ["docker", "image", "ls"] else 65536
        if len(output) > limit:
            raise ValueError("Command output exceeded safety limit")
        return output.strip()

    def command(self, *args, capture=True):
        if args[:2] == ("docker", "build") and self.runner == self._run:
            return self._run(list(map(str, args)), capture, self._build_output)
        return self.runner(list(map(str, args)), capture=capture)

    @staticmethod
    def _stream_build(args, environment, on_output):
        # Independent read/write handles avoid pipe deadlocks and preserve the
        # existing build timeout. Raw output stays in the root-only workspace.
        with tempfile.TemporaryDirectory(dir=Path(args[-1]).parent) as temporary:
            path = Path(temporary) / "build.log"
            with path.open("wb") as output:
                process = subprocess.Popen(
                    args, stdout=output, stderr=subprocess.STDOUT, env=environment
                )
                deadline = time.monotonic() + 1800
                pending = ""
                try:
                    with path.open("rb") as incoming:
                        while True:
                            chunk = incoming.read(65536)
                            if chunk:
                                pending += chunk.decode("utf-8", errors="replace")
                                lines = (
                                    pending.replace("\r\n", "\n").replace("\r", "\n").split("\n")
                                )
                                pending = lines.pop()
                                if len(pending) > 4096:
                                    lines.append(pending[:4096])
                                    pending = ""
                                if lines:
                                    on_output(lines)
                            elif process.poll() is not None:
                                break
                            else:
                                time.sleep(0.5)
                            if time.monotonic() > deadline:
                                raise subprocess.TimeoutExpired(args, 1800)
                            if incoming.tell() > 32 * 1024**2:
                                raise ValueError("Build output exceeded safety limit")
                    if pending:
                        on_output([pending])
                    if process.returncode:
                        raise subprocess.CalledProcessError(process.returncode, args)
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait()
        return ""

    def _append_log(self, line):
        if "-----BEGIN " in line and "PRIVATE KEY-----" in line:
            self.private_log_block = True
        if self.private_log_block:
            if "-----END " in line and "PRIVATE KEY-----" in line:
                self.private_log_block = False
            return
        line = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line)
        line = re.sub(r"(?i)\b(?:github_pat_|gh[pousr]_)[a-z0-9_]+", "[redacted]", line)
        line = re.sub(r"(?i)(authorization\s*[:=]\s*|bearer\s+).*", r"\1[redacted]", line)
        line = re.sub(
            r"(?i)(token|password|passkey|secret|api[_-]?key)(\s*[:=]\s*).*",
            r"\1\2[redacted]",
            line,
        )
        line = re.sub(r"(https?://)[^/\s@]+@", r"\1[redacted]@", line)
        line = re.sub(r"(https?://[^\s?]+)\?\S+", r"\1?[redacted]", line)
        line = "".join(c for c in line if c.isprintable()).strip()
        if line:
            self.log_lines.append(time.strftime("%H:%M:%S UTC ", time.gmtime()) + line[:200])
            self.log_lines = self.log_lines[-40:]

    def _build_output(self, lines):
        for line in lines:
            self._append_log(line)
        if self.last_status:
            self.status(*self.last_status)

    @staticmethod
    def _directory(path, owner=None):
        details = path.lstat()
        if not stat.S_ISDIR(details.st_mode) or path.is_symlink():
            raise ValueError("Unsafe update directory")
        if owner is not None and details.st_uid != owner:
            raise ValueError("Unexpected update directory owner")
        return path

    @staticmethod
    def _read_json(path, limit=1024 * 1024):
        details = path.lstat()
        if (
            not stat.S_ISREG(details.st_mode)
            or path.is_symlink()
            or details.st_nlink != 1
            or not 0 < details.st_size <= limit
        ):
            raise ValueError("Unsafe update file")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("Invalid update document")
        return value

    @staticmethod
    def _atomic_json(path, value, uid=10001, gid=10001):
        temporary = path.parent / ("." + path.name + "-" + uuid.uuid4().hex)
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chown(temporary, uid, gid)
        os.replace(temporary, path)

    @staticmethod
    def _atomic_text(path, value, uid=0, gid=0):
        temporary = path.parent / ("." + path.name + "-" + uuid.uuid4().hex)
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(value + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chown(temporary, uid, gid)
        os.replace(temporary, path)

    @staticmethod
    def _trusted_file(path, limit=65536):
        details = path.lstat()
        if (
            not stat.S_ISREG(details.st_mode)
            or path.is_symlink()
            or details.st_nlink != 1
            or details.st_uid != 0
            or details.st_mode & 0o022
            or not 0 < details.st_size <= limit
        ):
            raise ValueError("Unsafe root-owned update policy")
        return path.read_text(encoding="utf-8")

    def _trusted_policy(self):
        value = json.loads(self._trusted_file(self.policy))
        if set(value) not in (
            {"coreRepository", "agentRepository"},
            {"coreRepository", "agentRepository", "sourceRepository"},
        ):
            raise ValueError("Invalid update policy")
        expected = {
            "core": value["coreRepository"],
            "agent": value["agentRepository"],
        }
        if not all(
            isinstance(repository, str)
            and re.fullmatch(r"ghcr\.io/[a-z0-9_.-]+/[a-z0-9_.-]+", repository)
            for repository in expected.values()
        ):
            raise ValueError("Invalid trusted image repository")
        return expected

    def _trusted_source(self):
        value = json.loads(self._trusted_file(self.policy))
        repository = value.get("sourceRepository")
        if not isinstance(repository, str) or not re.fullmatch(
            r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository
        ):
            raise ValueError("Source builds require an explicit trusted GitHub repository")
        return repository

    def status(self, state, progress, message):
        current = (state, progress, message)
        if current != self.last_status:
            self._append_log(message)
        self.last_status = current
        self._atomic_json(
            self.updates / "status.json",
            {
                "schemaVersion": 1,
                "state": state,
                "progress": progress,
                "message": message,
                "operationId": self.operation,
                "fromVersion": self.request.get("fromVersion"),
                "toVersion": self.target,
                "steps": self.steps,
                "logs": self.log_lines,
                "updateMode": self.update_mode,
                "updateReason": self.update_reason,
                "changedServices": list(self.changed_roles) if self.update_mode else [],
                "attempt": self.attempt,
                "maxAttempts": self.max_attempts,
                "updatedAt": time.time(),
            },
        )

    @staticmethod
    def _tree_size(path):
        total = 0
        for root, directories, files in os.walk(path, followlinks=False):
            current = Path(root)
            for name in directories + files:
                candidate = current / name
                try:
                    details = candidate.lstat()
                except FileNotFoundError:
                    if candidate.name in {
                        "mediahub.db-wal",
                        "mediahub.db-shm",
                        "mediahub.db-journal",
                    }:
                        continue
                    raise
                if stat.S_ISLNK(details.st_mode):
                    raise ValueError("Configuration backup contains a symbolic link")
                if stat.S_ISREG(details.st_mode):
                    total += details.st_size
                    if total > 8 * 1024**3:
                        raise ValueError("Configuration backup is unexpectedly large")
        return total

    def _validate_request(self):
        request_path = self.updates / "request.json"
        request = self._read_json(request_path, 65536)
        expected_fields = {
            "schemaVersion",
            "operationId",
            "fromVersion",
            "toVersion",
            "stage",
            "manifestSha256",
        }
        if request.get("schemaVersion") == 3:
            expected_fields.add("fromCommit")
            if request.get("fromCommit") is not None and not re.fullmatch(
                r"[a-f0-9]{40}", str(request["fromCommit"])
            ):
                raise ValueError("Invalid installed commit")
        if set(request) != expected_fields:
            raise ValueError("Unexpected update request fields")
        if request["schemaVersion"] not in (1, 2, 3) or not ID.fullmatch(request["operationId"]):
            raise ValueError("Invalid update request")
        if not VERSION.fullmatch(request["fromVersion"]) or not VERSION.fullmatch(
            request["toVersion"]
        ):
            raise ValueError("Invalid update version")
        expected_stage = f"staging/{request['operationId']}"
        if request["stage"] != expected_stage:
            raise ValueError("Invalid update stage")
        if not re.fullmatch(r"[a-f0-9]{64}", request["manifestSha256"]):
            raise ValueError("Invalid manifest digest")
        stage = self.updates / "staging" / request["operationId"]
        self._directory(stage, owner=10001)
        source_mode = request["schemaVersion"] in (2, 3)
        manifest_path = stage / (
            "mediahub-source-release.json" if source_mode else "mediahub-release.json"
        )
        if sha256(manifest_path) != request["manifestSha256"]:
            raise ValueError("Manifest digest mismatch")
        manifest = self._read_json(manifest_path)
        if source_mode:
            self._validate_source_manifest(manifest, request, stage)
            running = self.updates / ("running-" + request["operationId"] + ".json")
            os.replace(request_path, running)
            return request, manifest, stage
        if set(manifest) != {
            "schemaVersion",
            "version",
            "images",
            "bundles",
            "updatePolicy",
        }:
            raise ValueError("Unexpected release manifest fields")
        if manifest["schemaVersion"] != 1 or manifest["version"] != request["toVersion"]:
            raise ValueError("Release manifest version mismatch")
        if manifest["updatePolicy"] != {
            "transactional": True,
            "rollbackRequired": True,
            "mediaIsOutOfScope": True,
        }:
            raise ValueError("Unsafe release policy")
        if set(manifest["images"]) != {"core", "agent"} or not all(
            isinstance(value, str) and IMAGE.fullmatch(value)
            for value in manifest["images"].values()
        ):
            raise ValueError("Unsafe image references")
        if set(manifest["bundles"]) != {"core", "agent"}:
            raise ValueError("Release bundles are incomplete")
        for role in ("core", "agent"):
            bundle = manifest["bundles"][role]
            expected_name = f"mediahub-{role}-image.tar.gz"
            if set(bundle) != {"name", "sha256"} or bundle["name"] != expected_name:
                raise ValueError("Unexpected release bundle")
            if not re.fullmatch(r"[a-f0-9]{64}", bundle["sha256"]):
                raise ValueError("Invalid bundle digest")
            path = stage / expected_name
            details = path.lstat()
            if (
                not stat.S_ISREG(details.st_mode)
                or path.is_symlink()
                or details.st_nlink != 1
                or not 0 < details.st_size <= MAX_BUNDLE
                or sha256(path) != bundle["sha256"]
            ):
                raise ValueError("Release bundle verification failed")
        running = self.updates / ("running-" + request["operationId"] + ".json")
        os.replace(request_path, running)
        return request, manifest, stage

    def _validate_source_manifest(self, manifest, request, stage):
        if set(manifest) != {"schemaVersion", "version", "source", "updatePolicy"}:
            raise ValueError("Unexpected source manifest fields")
        if (
            manifest["schemaVersion"] not in (2, 3)
            or manifest["schemaVersion"] != request["schemaVersion"]
            or manifest["version"] != request["toVersion"]
        ):
            raise ValueError("Source version mismatch")
        if manifest["updatePolicy"] != {
            "transactional": True,
            "rollbackRequired": True,
            "mediaIsOutOfScope": True,
        }:
            raise ValueError("Unsafe source update policy")
        source = manifest["source"]
        if not isinstance(source, dict) or set(source) != {
            "name",
            "sha256",
            "repository",
            "commit",
        }:
            raise ValueError("Invalid source metadata")
        if (
            source["name"] != "mediahub-source.tar.gz"
            or source["repository"] != self._trusted_source()
            or not isinstance(source["commit"], str)
            or not re.fullmatch(r"[a-f0-9]{40}", source["commit"])
            or not isinstance(source["sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", source["sha256"])
        ):
            raise ValueError("Untrusted source metadata")
        path = stage / source["name"]
        details = path.lstat()
        if (
            not stat.S_ISREG(details.st_mode)
            or path.is_symlink()
            or details.st_nlink != 1
            or not 0 < details.st_size <= 256 * 1024**2
            or sha256(path) != source["sha256"]
        ):
            raise ValueError("Source archive verification failed")

    @staticmethod
    def _extract_source(archive, destination):
        """Extract regular source files only; no links, devices or path escapes."""
        # The enclosing build workspace stays root-only (0700). Source modes
        # must remain readable after Docker COPY into non-root runtime images.
        destination.mkdir(mode=0o755)
        total = 0
        seen = set()
        with tarfile.open(archive, "r:gz") as bundle:
            for index, member in enumerate(bundle):
                path = PurePosixPath(member.name)
                if (
                    index >= 50000
                    or path.is_absolute()
                    or ".." in path.parts
                    or "\\" in member.name
                    or ":" in member.name
                    or not path.parts
                    or path.parts[0] != "mediahub-source"
                    or not (member.isfile() or member.isdir())
                    or path in seen
                ):
                    raise ValueError("Unsafe source archive entry")
                seen.add(path)
                if len(path.parts) == 1:
                    if not member.isdir():
                        raise ValueError("Invalid source archive root")
                    continue
                target = destination.joinpath(*path.parts[1:])
                if member.isdir():
                    target.mkdir(mode=0o755, parents=True, exist_ok=True)
                    continue
                total += member.size
                if member.size < 0 or total > 2 * 1024**3:
                    raise ValueError("Expanded source exceeds limit")
                target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                with bundle.extractfile(member) as incoming, target.open("xb") as outgoing:
                    shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
                target.chmod(0o755 if member.mode & 0o111 else 0o644)
        # A systemd UMask=0077 also masks mkdir(mode=0755); explicitly normalize
        # source-only directories, never the private enclosing workspace.
        for directory, _, _ in os.walk(destination):
            Path(directory).chmod(0o755)

    @staticmethod
    def _agent_fingerprint(source):
        """Fingerprint actual Agent build inputs; unknown recipes require a full build.

        Core always builds with Docker's layer cache to publish the new release
        version. Agent can remain running when its COPY/ADD inputs are unchanged.
        Derive inputs from the recipe so adding a new copied directory cannot
        silently leave the Agent on stale code.
        """
        recipe = source / "docker/Agent.Dockerfile"
        try:
            lines = recipe.read_text(encoding="utf-8").replace("\\\n", " ").splitlines()
        except (OSError, UnicodeError):
            return None
        inputs = {recipe}
        for name in (".dockerignore", "docker/Agent.Dockerfile.dockerignore"):
            if (source / name).is_file():
                inputs.add(source / name)
        for line in lines:
            line = line.strip()
            if re.match(r"#\s*(escape|syntax)\s*=", line, re.IGNORECASE):
                return None
            if not line or line.startswith("#"):
                continue
            words = line.split(None, 1)
            instruction = words[0]
            arguments = words[1] if len(words) == 2 else ""
            # Alternate syntax, build-context mounts and ONBUILD can introduce
            # inputs this deliberately small parser cannot safely determine.
            if "--mount" in line or "<<" in line or instruction.upper() == "ONBUILD":
                return None
            if instruction.upper() not in {"COPY", "ADD"}:
                continue
            if arguments.startswith("--"):
                return None
            try:
                parts = (
                    json.loads(arguments) if arguments.startswith("[") else shlex.split(arguments)
                )
            except (ValueError, TypeError):
                return None
            if not isinstance(parts, list) or len(parts) < 2:
                return None
            for value in parts[:-1]:
                if not isinstance(value, str) or re.search(r"[\\$*?\[\]:]", value):
                    return None
                relative = PurePosixPath(value)
                if relative.is_absolute() or ".." in relative.parts:
                    return None
                path = source / relative
                if not path.exists():
                    return None
                if path.is_dir():
                    inputs.add(path)
                    inputs.update(path.rglob("*"))
                else:
                    inputs.add(path)
        digest = hashlib.sha256(b"mediahub-agent-inputs-v2\0")
        for path in sorted(inputs):
            relative = path.relative_to(source).as_posix()
            content = path.read_bytes() if path.is_file() else b""
            if relative == "pyproject.toml":
                content = re.sub(
                    rb'(?m)^version = "[0-9]+\.[0-9]+\.[0-9]+"\r?$', b'version = "release"', content
                )
            elif relative == "backend/mediahub/__init__.py":
                content = re.sub(
                    rb'(?m)^__version__ = "[0-9]+\.[0-9]+\.[0-9]+"\r?$',
                    b'__version__ = "release"',
                    content,
                )
            digest.update(relative.encode() + b"\0")
            digest.update(b"file\0" if path.is_file() else b"directory\0")
            digest.update(str(path.stat().st_mode & 0o111).encode() + b"\0")
            digest.update(hashlib.sha256(content).digest())
        return digest.hexdigest()

    def _reusable_agent(self, fingerprint):
        # Only trust an identity recorded by this root-owned helper after health
        # verification, bound to the currently configured immutable image.
        if fingerprint is None:
            return None
        try:
            cache = json.loads(self._trusted_file(self.root / "agent-build-cache.json"))
            image = cache["agentImage"]
            compose = json.loads(self._trusted_file(self.compose, 2 * 1024**2))
            if (
                cache["agentFingerprint"] == fingerprint
                and isinstance(image, str)
                and LOADED_IMAGE.fullmatch(image)
                and compose["services"]["agent"]["image"] == image
                and self.command("docker", "image", "inspect", "--format", "{{.Id}}", image)
                == image
            ):
                container = self._compose_command("ps", "-q", "agent")
                if (
                    container
                    and self.command("docker", "inspect", "--format", "{{.Image}}", container)
                    == image
                    and self.command(
                        "docker", "inspect", "--format", "{{.State.Running}}", container
                    )
                    == "true"
                ):
                    return image
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            pass
        return None

    def _build_source_images(self, stage, manifest):
        """Build before stopping services. Never pass credentials or host data to Docker."""
        free = shutil.disk_usage(self.root).free
        if free < 8 * 1024**3:
            raise BuildSpaceError(free)
        workspace = self.root / ("source-build-" + self.operation)
        workspace.mkdir(mode=0o700)
        try:
            archive = workspace / "source.tar.gz"
            shutil.copyfile(stage / manifest["source"]["name"], archive)
            # Recheck the private, root-owned copy, not the mutable Core-owned spool.
            if sha256(archive) != manifest["source"]["sha256"]:
                raise ValueError("Source changed while preparing the build")
            source = workspace / "source"
            self._extract_source(archive, source)
            project = tomllib.loads((source / "pyproject.toml").read_text())
            if project.get("project", {}).get("version") != manifest["version"]:
                raise ValueError("Source version does not match requested version")
            images = {}
            fingerprint = self._agent_fingerprint(source)
            embedded = self._embedded()
            reusable_agent = None if embedded else self._reusable_agent(fingerprint)
            self.changed_roles = ("core",) if embedded or reusable_agent else ("core", "agent")
            self.update_mode = "fast" if reusable_agent else "full"
            self.update_reason = (
                "Agent build inputs are unchanged; only Core needs rebuilding."
                if reusable_agent
                else "Agent inputs changed or no verified reusable Agent image is available."
            )
            if fingerprint is None:
                self.update_reason = (
                    "Agent build inputs could not be determined; rebuilding both services."
                )
            self.status(
                "building",
                61,
                ("Fast update selected. " if reusable_agent else "Full update selected. ")
                + self.update_reason,
            )
            for step in self.steps:
                if step["id"] == "build":
                    step["label"] = (
                        "Fast update: build Core only" if reusable_agent else "Build Core and Agent"
                    )
            for index, role in enumerate(("core",) if embedded else ("core", "agent")):
                if role == "agent" and reusable_agent:
                    images[role] = reusable_agent
                    self.status("building", 67, "Agent source unchanged; keeping the running Agent")
                    continue
                self.status(
                    "building", 62 + index * 5, f"Building {role} from GitHub source on this server"
                )
                dockerfile = "docker/Dockerfile" if role == "core" else "docker/Agent.Dockerfile"
                if not (source / dockerfile).is_file():
                    raise ValueError("Source Dockerfile is missing")
                tag = f"mediahub-{role}:source-{manifest['version']}-{manifest['source']['sha256'][:12]}"
                self.command(
                    "docker",
                    "build",
                    "--progress=plain",
                    "--file",
                    source / dockerfile,
                    "--tag",
                    tag,
                    "--label",
                    "org.opencontainers.image.revision=" + manifest["source"]["commit"],
                    source,
                    capture=False,
                )
                image_id = self.command("docker", "image", "inspect", "--format", "{{.Id}}", tag)
                if not LOADED_IMAGE.fullmatch(image_id):
                    raise ValueError("Source build did not produce a valid image")
                # Exercise the image's actual non-root user before downtime.
                # No network, host mounts, credentials or production state.
                self.command(
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    "none",
                    "--read-only",
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--memory",
                    "128m",
                    "--pids-limit",
                    "64",
                    "--entrypoint",
                    "python",
                    image_id,
                    "-c",
                    "import agent, mediahub, os; from pathlib import Path; "
                    "assert os.geteuid() != 0; "
                    "assert all(os.access(p, os.R_OK | (os.X_OK if p.is_dir() else 0)) "
                    "for root in ('/app/agent', '/app/backend', '/app/apps') "
                    "for p in Path(root).rglob('*'))",
                    capture=False,
                )
                images[role] = image_id
            self.pending_build_cache = (
                None
                if embedded
                else {
                    "agentFingerprint": fingerprint,
                    "agentImage": images["agent"],
                }
            )
            return images
        finally:
            shutil.rmtree(workspace)

    def _compose_command(self, *args, capture=True):
        return self.command("docker", "compose", "-f", self.compose, *args, capture=capture)

    def _load_release_image(self, role, stage, manifest):
        """Load a verified offline bundle and give its image an immutable local tag.

        Docker archives exported from a registry digest can legitimately load by
        image ID only.  The bundle hash has already been validated against the
        trusted release manifest, so the loaded ID is safe to bind to a local,
        version-and-bundle-specific tag without contacting a registry.
        """
        bundle = manifest["bundles"][role]
        output = self.command("docker", "load", "--input", stage / bundle["name"])
        candidates = []
        for line in output.splitlines():
            for prefix in ("Loaded image ID: ", "Loaded image: "):
                if line.startswith(prefix):
                    candidates.append(line.removeprefix(prefix).strip())
        if len(candidates) != 1:
            raise ValueError("Offline image bundle did not identify exactly one image")
        image_id = self.command("docker", "image", "inspect", "--format", "{{.Id}}", candidates[0])
        if not LOADED_IMAGE.fullmatch(image_id):
            raise ValueError("Offline image bundle returned an invalid image ID")
        local_tag = f"mediahub-{role}:release-{manifest['version']}-{bundle['sha256'][:12]}"
        self.command("docker", "tag", image_id, local_tag)
        inspected = self.command("docker", "image", "inspect", "--format", "{{.Id}}", local_tag)
        if inspected != image_id:
            raise ValueError("Offline image tag verification failed")
        return local_tag

    def _wait(self, service, health=False, timeout=150):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            identifier = self._compose_command("ps", "-q", service)
            if identifier:
                template = "{{.State.Health.Status}}" if health else "{{.State.Running}}"
                state = self.command("docker", "inspect", "--format", template, identifier)
                if state == ("healthy" if health else "true"):
                    return
            self.sleep(2)
        raise HealthVerificationError(f"{service} did not become healthy")

    def installed_source(self):
        path = self.updates / "installed-source.json"
        if not path.exists():
            return {}
        value = json.loads(self._trusted_file(path, 4096))
        if not isinstance(value, dict) or not re.fullmatch(
            r"[a-f0-9]{40}", str(value.get("commit", ""))
        ):
            raise ValueError("Invalid installed source marker")
        return value

    def _legacy_version_request(self, request, installed):
        # Releases 0.5.29-31 shipped __version__=0.5.28. Accept only that
        # historical mismatch, with independent root marker + running image
        # revision + running project metadata evidence. All other mismatches
        # retain the normal rejection, including concurrent/stale requests.
        if (
            request.get("schemaVersion") != 3
            or request.get("fromVersion") != "0.5.28"
            or installed not in {"0.5.29", "0.5.30", "0.5.31"}
        ):
            return False
        source = self.installed_source()
        if (
            source.get("repository") != self._trusted_source()
            or not source.get("commit")
            or request.get("fromCommit") != source["commit"]
        ):
            return False
        identifier = self._compose_command("ps", "-q", "core").strip()
        if not identifier or "\n" in identifier:
            return False
        labels = json.loads(
            self.command("docker", "inspect", "--format", "{{json .Config.Labels}}", identifier)
        )
        if (
            not isinstance(labels, dict)
            or labels.get("org.opencontainers.image.revision") != source["commit"]
            or labels.get("com.docker.compose.project") != "mediahub-platform"
            or labels.get("com.docker.compose.service") != "core"
        ):
            return False
        probe = (
            "import json,tomllib,mediahub; from pathlib import Path; "
            "p=tomllib.loads(Path('/app/pyproject.toml').read_text()); "
            "print(json.dumps({'reported':mediahub.__version__, 'project':p['project']['version']}))"
        )
        versions = json.loads(self.command("docker", "exec", identifier, "python", "-c", probe))
        return versions == {"reported": request["fromVersion"], "project": installed}

    def write_installed_source(self, source):
        path = self.updates / "installed-source.json"
        self._atomic_json(
            path, {"repository": source["repository"], "commit": source["commit"]}, uid=0, gid=0
        )
        path.chmod(0o644)

    def _backup_preflight(self):
        total = sum(self._tree_size(self.root / name) for name in self._state_directories())
        if shutil.disk_usage(self.root).free < total * 2 + 1024**3:
            raise ValueError("Insufficient space for rollback snapshot")
        return total

    def _state_directories(self):
        if self._embedded():
            return ("data", "agent")
        return tuple("data" if role == "core" else "agent" for role in self.changed_roles)

    def _record_failure(self, error):
        # Keep detailed errors out of Core-readable status and the journal.
        try:
            directory = self.root / "update-diagnostics"
            directory.mkdir(mode=0o700, exist_ok=True)
            self._directory(directory, owner=0)
            if directory.stat().st_mode & 0o077:
                raise ValueError("Unsafe diagnostic directory permissions")
            descriptor = os.open(
                directory / "last-failure.log",
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                0o600,
            )
            with os.fdopen(descriptor, "w") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write("Operation: " + str(self.operation) + "\n")
                stream.write("".join(traceback.format_exception(error))[-65536:])
            self._append_log(
                "Update failure: " + type(error).__name__ + "; private diagnostics saved"
            )
        except (OSError, ValueError):
            self._append_log("Update failed; private diagnostics could not be saved")

    def _copy_configuration(self, backup):
        temporary = self.backups / ("." + self.operation + "-preparing")
        if backup.exists() or temporary.exists():
            raise ValueError("Rollback snapshot destination already exists")
        temporary.mkdir(mode=0o700, parents=True)
        try:
            shutil.copy2(self.compose, temporary / "compose.json")
            shutil.copy2(self.installed_version, temporary / "installed-version")
            helpers = self.root / "local-apps/vpn-helper-images.json"
            if helpers.exists():
                self._helper_references(helpers)
                shutil.copy2(helpers, temporary / "vpn-helper-images.json")
            marker = self.updates / "installed-source.json"
            if marker.exists():
                self.installed_source()  # Validate before copying root-owned metadata.
                shutil.copy2(marker, temporary / "installed-source.json")
            for name in self._state_directories():
                self._copy_state(self.root / name, temporary / name, name)
            marker = temporary / ".mediahub-rollback"
            marker.write_text(backup.name + "\n", encoding="ascii")
            marker.chmod(0o600)
            os.replace(temporary, backup)
        except Exception:
            shutil.rmtree(temporary, ignore_errors=True)
            raise

    def _copy_state(self, source, destination, name):
        # SQLite's WAL/SHM files can appear/disappear even between two directory
        # scans. Use its online backup API for one coherent database, including
        # committed WAL rows, rather than copying transient sidecars separately.
        excluded = ("storage-control",) if name == "data" else ()
        database = source / "mediahub.db"
        if name == "data" and database.exists():
            excluded += ("mediahub.db", "mediahub.db-wal", "mediahub.db-shm", "mediahub.db-journal")
        shutil.copytree(
            source,
            destination,
            symlinks=False,
            ignore=lambda directory, names: excluded if Path(directory) == source else (),
        )
        self._copy_ownership(source, destination, excluded)
        if "mediahub.db" in excluded:
            details = database.lstat()
            if not stat.S_ISREG(details.st_mode):
                raise ValueError("Configuration database is not a regular file")
            target = destination / "mediahub.db"
            self._snapshot_database(database, target)
            shutil.copystat(database, target)
            os.chown(target, details.st_uid, details.st_gid, follow_symlinks=False)

    @staticmethod
    def _snapshot_database(database, target):
        deadline = time.monotonic() + 30

        def progress(*_):
            if time.monotonic() >= deadline:
                raise TimeoutError("Database snapshot timed out")

        with contextlib.closing(
            sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        ) as incoming:
            with contextlib.closing(sqlite3.connect(target)) as outgoing:
                incoming.backup(outgoing, pages=256, progress=progress, sleep=0.1)
                outgoing.execute("PRAGMA journal_mode=DELETE")

    @staticmethod
    def _copy_ownership(source, destination, excluded=()):
        # copytree/copy2 preserve modes and timestamps, not uid/gid. Losing
        # ownership makes restored secrets unreadable to non-root containers.
        if not hasattr(os, "chown"):
            return
        for target in [destination, *destination.rglob("*")]:
            relative = target.relative_to(destination)
            original = source / relative
            if relative.parts and relative.parts[0] in excluded:
                continue
            details = original.lstat()
            if stat.S_ISLNK(details.st_mode):
                raise ValueError("Configuration ownership reference contains a symbolic link")
            if target.is_symlink():
                raise ValueError("Configuration ownership destination contains a symbolic link")
            os.chown(target, details.st_uid, details.st_gid, follow_symlinks=False)

    def _restore_configuration(self, backup):
        self._compose_command("stop", "-t", "30", *self.changed_roles, capture=False)
        shutil.copy2(backup / "compose.json", self.compose)
        if (backup / "installed-version").exists():
            shutil.copy2(backup / "installed-version", self.installed_version)
        marker = self.updates / "installed-source.json"
        if (backup / "installed-source.json").exists():
            shutil.copy2(backup / "installed-source.json", marker)
        else:
            marker.unlink(missing_ok=True)
        for name in self._state_directories():
            current = self.root / name
            suffix = "" if self.attempt == 1 else f"-attempt-{self.attempt}"
            failed = self.root / f"{name}.failed-{self.operation}{suffix}"
            if failed.exists():
                raise ValueError("Rollback destination already exists")
            os.replace(current, failed)
            try:
                self._copy_state(backup / name, current, name)
                if name == "data" and (failed / "storage-control").exists():
                    os.replace(failed / "storage-control", current / "storage-control")
            except Exception:
                if current.exists():
                    shutil.rmtree(current)
                os.replace(failed, current)
                raise
        if "agent" in self.changed_roles:
            self._compose_command("up", "-d", "--no-deps", "agent", capture=False)
        if not self._embedded():
            self._wait("agent")
        self._compose_command("up", "-d", "--no-deps", "core", capture=False)
        self._wait("core", health=True)

    @staticmethod
    def _helper_references(path):
        value = HostUpdater._read_json(path, 65536)
        images, previous = value.get("images"), value.get("previousImages", [])
        if not isinstance(images, dict) or not isinstance(previous, list):
            raise ValueError("Invalid helper image registry")
        references = [*images.values(), *previous]
        if any(
            not isinstance(item, str) or not LOADED_IMAGE.fullmatch(item) for item in references
        ):
            raise ValueError("Invalid helper image identity")
        return set(references)

    def _protected_image_ids(self, evidence=None):
        """Protect all containers, current recipes and retained rollback identities."""
        protected = set()

        def protect(image, reason):
            protected.add(image)
            if evidence is not None:
                evidence.setdefault(image, set()).add(reason)

        def rollback(path):
            label = path.parent.name
            return (
                "rollback:" + label
                if re.fullmatch(r"[a-f0-9]{32}(?:-attempt-[0-9]{1,3})?", label)
                else "rollback"
            )

        backups = (
            [path for path in self.backups.iterdir() if path.is_dir()]
            if self.backups.exists()
            else []
        )
        if any(
            path.is_symlink() or path.resolve().parent != self.backups.resolve() for path in backups
        ):
            raise ValueError("Unsafe rollback directory")
        compose_files = [self.compose] + [path / "compose.json" for path in backups]
        for app in ("mediavpn", "mediaseed"):
            path = self.root / "local-apps" / app / "compose.json"
            if path.exists():
                compose_files.append(path)
        for path in compose_files:
            value = self._read_json(path, 2 * 1024 * 1024)
            for service in value["services"].values():
                reference = service.get("image")
                if not reference:
                    continue
                image = self.command("docker", "image", "inspect", "--format", "{{.Id}}", reference)
                if not LOADED_IMAGE.fullmatch(image):
                    raise ValueError("Rollback image could not be verified")
                protect(image, rollback(path) if path.parent.parent == self.backups else "compose")
        for path in [
            self.root / "local-apps/vpn-helper-images.json",
            *(backup / "vpn-helper-images.json" for backup in backups),
        ]:
            if path.exists():
                refs = self._helper_references(path)
                current = (
                    self._read_json(path, 65536)["images"].values() if evidence is not None else ()
                )
                for image in refs:
                    protect(
                        image,
                        rollback(path)
                        if path.parent.parent == self.backups
                        else ("current" if image in current else "previous"),
                    )
        containers = self.command("docker", "ps", "-aq").splitlines()
        if evidence is not None and containers:
            if (
                not all(re.fullmatch("[a-f0-9]{12}", value) for value in containers)
                or len(containers) > 4096
            ):
                raise ValueError("Invalid container identity")
            # One immutable lookup per group. Avoid two Docker CLI startups per container.
            for start in range(0, len(containers), 128):
                group = containers[start : start + 128]
                results = self.command(
                    "docker",
                    "inspect",
                    "--type",
                    "container",
                    "--format",
                    "{{.Id}} {{.Image}} {{.State.Status}}",
                    *group,
                ).splitlines()
                for expected, record in zip(group, results, strict=True):
                    container, image, state = record.split()
                    if (
                        not re.fullmatch("[a-f0-9]{64}", container)
                        or container[:12] != expected
                        or not LOADED_IMAGE.fullmatch(image)
                    ):
                        raise ValueError("Container image could not be verified")
                    kind = {
                        "running": "running",
                        "exited": "stopped",
                        "created": "stopped",
                        "paused": "paused",
                    }.get(state, "container")
                    protect(image, kind + ":" + expected)
        else:
            for container in containers:
                image = self.command("docker", "inspect", "--format", "{{.Image}}", container)
                if not LOADED_IMAGE.fullmatch(image):
                    raise ValueError("Container image could not be verified")
                protected.add(image)
        return protected

    @staticmethod
    def _owned_helper(image):
        """Only explicit MediaHub provenance qualifies, never a proxy product name."""
        labels = image.get("Config", {}).get("Labels") or {}
        tags = image.get("RepoTags") or []
        if len(tags) != 1:
            return None
        tag = tags[0]
        gateway = re.fullmatch(r"mediahub-web-gateway:([a-f0-9]{16})", tag)
        relay = re.fullmatch(r"mediahub-vpn-relay:(1|[a-f0-9]{16})", tag)
        component = "vpn-gateway" if gateway else "vpn-relay" if relay else None
        source = labels.get(
            "org.mediahub.gateway.source" if gateway else "org.mediahub.vpn.relay-source"
        )
        if (
            not component
            or not isinstance(source, str)
            or not re.fullmatch(r"[a-f0-9]{64}", source)
            or labels.get("org.mediahub.managed-component", component) != component
            or (gateway and gateway[1] != source[:16])
            or (relay and relay[1] != "1" and relay[1] != source[:16])
        ):
            return None
        return {
            "id": image["Id"],
            "tags": tags,
            "component": component,
            "sourceFingerprint": source,
        }

    def cleanup_preview(self):
        registry = self.root / "local-apps/vpn-helper-images.json"
        if not registry.exists():
            return []  # An old installation has no authoritative current recipe ledger.
        protected = self._protected_image_ids()
        candidates = []
        identifiers = set()
        for prefix in ("mediahub-web-gateway:*", "mediahub-vpn-relay:*"):
            identifiers.update(
                self.command(
                    "docker", "image", "ls", "-q", "--no-trunc", "--filter", "reference=" + prefix
                ).splitlines()
            )
        for identifier in sorted(identifiers):
            if not LOADED_IMAGE.fullmatch(identifier) or identifier in protected:
                continue
            rows = json.loads(self.command("docker", "image", "inspect", identifier))
            if not isinstance(rows, list) or len(rows) != 1 or rows[0].get("Id") != identifier:
                raise ValueError("Helper image identity changed")
            owned = self._owned_helper(rows[0])
            if owned:
                candidates.append(owned)
        return candidates[:100]

    def _cleanup_helper_images(self, progress=None):
        planned = self.cleanup_preview()
        result = progress if progress is not None else {}
        result.update(planned=planned, removedImageIds=[])
        for candidate in planned:
            # Re-read recipes, rollback ledgers, every stopped/running container
            # and image ownership immediately before deleting an immutable ID.
            current = {row["id"]: row for row in self.cleanup_preview()}
            if current.get(candidate["id"]) != candidate:
                continue
            self.command("docker", "image", "rm", candidate["id"])
            result["removedImageIds"].append(candidate["id"])
        return result

    def _cleanup_update_images(self):
        """Only remove owned source images, preserving containers and rollback images."""
        protected = self._protected_image_ids()
        candidates = {}
        listing = self.command("docker", "image", "ls", "--no-trunc", "--format", "{{json .}}")
        for line in listing.splitlines():
            row = json.loads(line)
            image = row["ID"]
            tag = row["Repository"] + ":" + row["Tag"]
            candidates.setdefault(image, []).append(tag)
        removed = 0
        for image, tags in candidates.items():
            if image in protected or not LOADED_IMAGE.fullmatch(image):
                continue
            if len(tags) != 1 or not all(
                re.fullmatch(
                    r"mediahub-(core|agent):source-[0-9]+\.[0-9]+\.[0-9]+-[a-f0-9]{12}", tag
                )
                for tag in tags
            ):
                continue
            if image in self._protected_image_ids():
                continue
            if self.command("docker", "image", "inspect", "--format", "{{.Id}}", tags[0]) != image:
                continue
            # No --force: Docker provides a final guard against container use.
            self.command("docker", "image", "rm", image)
            removed += len(tags)
        self._append_log(
            f"Cleanup removed {removed} unused MediaHub source tags; rollback images retained"
        )

    def _cleanup_after_success(self, stage):
        # Maintenance is best effort and must never roll back a verified update.
        try:
            shutil.rmtree(stage)
            backups = sorted(
                (
                    path
                    for path in self.backups.iterdir()
                    if not path.is_symlink()
                    and path.is_dir()
                    and re.fullmatch(r"[a-f0-9]{32}(?:-attempt-[2-9][0-9]*)?", path.name)
                    and not (path / ".mediahub-rollback").is_symlink()
                    and (path / ".mediahub-rollback").is_file()
                    and self._trusted_file(path / ".mediahub-rollback", 128).strip() == path.name
                ),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
            for old in backups[2:]:
                if old.is_symlink() or old.resolve().parent != self.backups.resolve():
                    raise ValueError("Unsafe backup path")
                shutil.rmtree(old)
            self._cleanup_update_images()
            self._cleanup_helper_images()
        except Exception:
            self._append_log("Update succeeded; some optional cleanup could not be completed")
        self.status("succeeded", 100, f"MediaHub {self.target} installed successfully")

    def _cleanup_staging(self, *, collect=None, approved=None):
        """Unlink only known, old updater files; never recurse into directories."""
        staging = self.updates / "staging"
        self._directory(staging, owner=10001)
        if staging.is_mount() or staging.resolve().parent != self.updates.resolve():
            raise ValueError("Unsafe staging root")
        allowed = {
            "github-source.tar.gz",
            "mediahub-source.tar.gz",
            "mediahub-source-release.json",
            "mediahub-release.json",
            "mediahub-core-image.tar.gz",
            "mediahub-agent-image.tar.gz",
        }
        cutoff = time.time() - 86400
        removed = 0
        for stage in staging.iterdir():
            if not ID.fullmatch(stage.name) or stage.is_symlink() or not stage.is_dir():
                continue
            if stage.is_mount() or stage.stat().st_dev != staging.stat().st_dev:
                continue
            if stage.stat().st_mtime >= cutoff:
                continue
            for path in stage.iterdir():
                info = path.lstat()
                if (
                    path.name in allowed
                    and stat.S_ISREG(info.st_mode)
                    and not path.is_symlink()
                    and not path.is_mount()
                    and info.st_dev == staging.stat().st_dev
                    and info.st_mtime < cutoff
                ):
                    key = (stage.name,) + self._cache_key(path, info)
                    if collect is not None:
                        collect.add(key)
                        continue
                    if approved is not None and key not in approved:
                        continue
                    fd = os.open(stage, os.O_NOFOLLOW | os.O_DIRECTORY | os.O_RDONLY)
                    try:
                        observed = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
                        if (stage.name,) + self._cache_key(
                            path, observed
                        ) != key or path.is_mount():
                            raise ValueError("Staging file changed")
                        os.unlink(path.name, dir_fd=fd)
                        removed += 1
                    finally:
                        os.close(fd)
            # Unknown files, subdirectories, symlinks and media are left alone.
            if collect is None and approved is None and not any(stage.iterdir()):
                stage.rmdir()
        return removed

    def install_cleanup_access(self, dropin=None):
        """Add only package-archive write access; preserve other unit restrictions."""
        directory = dropin if dropin is not None else CLEANUP_DROPIN
        directory.mkdir(mode=0o755, parents=True, exist_ok=True)
        self._directory(directory, owner=0)
        path = directory / "package-cache.conf"
        content = "[Service]\nReadWritePaths=-/var/cache/apt/archives\n"
        if path.exists() or path.is_symlink():
            if self._trusted_file(path).strip() != content.strip():
                raise ValueError("Refusing to replace an unrelated package-cache override")
        else:
            self._atomic_text(path, content)
        # Reload also on retries after an interrupted previous reload.
        self.command("systemctl", "daemon-reload", capture=False)

    def _cleanup_package_cache(self, *, collect=None, approved=None):
        """Remove completed .deb archives under APT's lock, never partial downloads."""
        root = APT_ARCHIVES
        if not root.exists():
            return 0  # Non-APT hosts have no package archive cache.
        self._directory(root, owner=0)
        removed = 0
        with contextlib.ExitStack() as stack:
            if collect is None:
                flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
                lock = stack.enter_context(os.fdopen(os.open(root / "lock", flags, 0o640), "r+"))
                if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                    raise ValueError("Invalid package cache lock")
                fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            device = root.stat().st_dev
            for path in root.glob("*.deb"):
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_dev == device and not path.is_mount():
                    key = self._cache_key(path, info)
                    if collect is not None:
                        collect.add(key)
                    elif approved is None or key in approved:
                        path.unlink()
                        removed += 1
        return removed

    @staticmethod
    def _cache_key(path, info):
        return (
            path.name,
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )

    def _maintenance_plan(self, checked_at):
        """Host-computed inventory. No path, selector or image is accepted from a browser."""
        evidence = {}
        protected = self._protected_image_ids(evidence)
        trusted_helpers = (self.root / "local-apps/vpn-helper-images.json").exists()
        listing = self.command("docker", "image", "ls", "--no-trunc", "--format", "{{json .}}")
        identifiers = set()
        for line in listing.splitlines():
            record = json.loads(line)
            if record["Repository"] in (
                "mediahub-core",
                "mediahub-agent",
                "mediahub-vpn-relay",
                "mediahub-web-gateway",
            ) and LOADED_IMAGE.fullmatch(record["ID"]):
                identifiers.add(record["ID"])
        images = []
        for image in sorted(identifiers):
            details = json.loads(self.command("docker", "image", "inspect", image))
            if len(details) != 1 or details[0]["Id"] != image:
                raise ValueError("Image identity changed")
            row = details[0]
            tags = row.get("RepoTags") or []
            if len(tags) != 1:
                continue
            owned = self._owned_helper(row)
            reasons = set(evidence.get(image, ()))
            if owned:
                if not trusted_helpers:
                    reasons.add("no-ledger")
            else:
                matched = re.fullmatch(
                    r"mediahub-(core|agent):source-\d+\.\d+\.\d+-[a-f0-9]{12}", tags[0]
                )
                revision = (row["Config"].get("Labels") or {}).get(
                    "org.opencontainers.image.revision"
                )
                if (
                    not matched
                    or not isinstance(revision, str)
                    or not re.fullmatch(r"[a-f0-9]{40}", revision)
                ):
                    continue
                owned = {
                    "id": image,
                    "component": matched[1],
                    "tags": tags,
                    "sourceFingerprint": revision,
                }
            if image in protected and not reasons:
                raise ValueError("Missing ownership explanation")
            images.append({**owned, "references": sorted(reasons)})
        if len(images) > 128 or any(len(row["references"]) > 128 for row in images):
            raise ValueError("Review too large")
        staged, packages = set(), set()
        self._cleanup_staging(collect=staged)
        self._cleanup_package_cache(collect=packages)
        data = {
            "images": images,
            "hasHelperLedger": trusted_helpers,
            "checkedAt": checked_at,
            "stagingCount": len(staged),
            "packageCount": len(packages),
            "cacheBytes": sum(x[-3] for x in staged) + sum(x[-3] for x in packages),
        }
        signed = json.dumps([data, sorted(staged), sorted(packages)], sort_keys=True).encode()
        data["revision"] = hashlib.sha256(signed).hexdigest()
        if len(json.dumps(data, indent=2)) > 131072:
            raise ValueError("Review too large")
        return data, staged, packages

    def _apply_maintenance(self, plan, helper_cleanup):
        review, staged, packages = plan
        self._cleanup_staging(approved=staged)
        candidates = [row for row in review["images"] if not row["references"]]
        helpers = [row for row in candidates if row["component"] in ("vpn-relay", "vpn-gateway")]
        helper_cleanup.update(planned=helpers, removedImageIds=[])
        for row in candidates:
            # Fresh inventory just before each immutable Docker operation, even for
            # stopped containers and rollbacks created after the user reviewed it.
            current = self._maintenance_plan(review["checkedAt"])[0]["images"]
            if row not in current:
                raise ValueError("Image use changed")
            self.command("docker", "image", "rm", "--no-prune", row["id"])
            if row in helpers:
                helper_cleanup["removedImageIds"].append(row["id"])
        self._cleanup_package_cache(approved=packages)

    def _maintenance(self, request):
        preview = request.get("action") == "maintenance-preview"
        keys = (
            {"action", "operationId"}
            if preview
            else {"action", "operationId", "revision", "checkedAt"}
        )
        operation = request.get("operationId")
        if not isinstance(operation, str) or not ID.fullmatch(operation):
            raise ValueError("Invalid maintenance request")
        path = self.updates / "maintenance-status.json"
        running = self.updates / ("maintenance-running-" + operation + ".json")
        before = shutil.disk_usage(self.root).free
        helper_cleanup = {"planned": [], "removedImageIds": []}

        def report(state, message, review=None):
            free = shutil.disk_usage(self.root).free
            self._atomic_json(
                path,
                {
                    "operationId": operation,
                    "state": state,
                    "message": message,
                    "kind": "preview" if preview else "cleanup",
                    "freeBytes": free,
                    "freeBytesBefore": before,
                    "freeBytesChange": free - before,
                    "reclaimedBytes": 0 if preview else max(0, free - before),
                    "updatedAt": time.time(),
                    "helperCleanup": helper_cleanup,
                    **({"review": review} if review else {}),
                },
                uid=10001,
                gid=10001,
            )

        report(
            "running",
            "Checking cleanup ownership and rollback references."
            if preview
            else "Rechecking the approved cleanup.",
        )
        os.replace(self.updates / "request.json", running)
        try:
            if set(request) != keys or request["action"] not in (
                "maintenance-preview",
                "maintenance",
            ):
                report("failed", "Preview the current cleanup plan before approving it.")
                return
            now = int(time.time())
            checked_at = now if preview else request["checkedAt"]
            if type(checked_at) is not int or not 0 <= now - checked_at <= 600:
                report("failed", "Cleanup review expired. Preview it again.")
                return
            plan = self._maintenance_plan(checked_at)
            if preview:
                report("review", "Review the cleanup plan. Nothing has been removed.", plan[0])
                return
            if plan[0]["revision"] != request["revision"]:
                report("failed", "Cleanup candidates or references changed. Preview them again.")
                return
            self._apply_maintenance(plan, helper_cleanup)
            report(
                "succeeded",
                "Approved update files, package archives and unused MediaHub images were cleaned. Rollback files and media were preserved.",
            )
        except Exception:
            report(
                "failed",
                "Could not verify the cleanup plan. Check Docker access, update staging and rollback references."
                if preview
                else "Maintenance stopped before completing all cleanup steps. Media and app data were preserved. Check the host updater and Docker access.",
            )
        finally:
            running.unlink(missing_ok=True)

    def _app_package(self, request):
        app = request.get("app")
        operation = request.get("operationId")
        location = request.get("location")
        library = request.get("libraryLocation", "")
        confirmed = request.get("confirmedCatalog")
        fields = {"action", "app", "operationId", "location", "confirmedCatalog"}
        if (
            set(request) not in (fields, fields | {"libraryLocation"})
            or not isinstance(confirmed, str)
            or not re.fullmatch("[a-f0-9]{64}", confirmed)
            or not isinstance(library, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{0,100}", library)
            or ("libraryLocation" in request and app != "mediaupload")
            or app not in ("plex-gpu-transcoder", "video-downloader", "mediaupload")
            or not isinstance(operation, str)
            or not re.fullmatch(r"[0-9a-f]{32}", operation)
            or not isinstance(location, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{0,100}", location)
        ):
            raise ValueError("Invalid app package request")
        script = self.root / "app_package_host.py"
        for name in ("app_package_host.py", "app_package_fetch.py", "app-package-releases.json"):
            path = self.root / name
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError("App package controller ownership changed")
        running = self.updates / ("package-running-" + operation + ".json")
        os.replace(self.updates / "request.json", running)
        try:
            self.command(
                "systemd-run",
                "--quiet",
                "--wait",
                "--collect",
                "--unit=mediahub-app-package-" + app,
                "/usr/bin/python3",
                str(script),
                str(self.root),
                app,
                operation,
                location,
                *([library] if library else []),
                "--confirmed-catalog",
                confirmed,
            )
        except subprocess.SubprocessError:
            status_path = self.updates / ("package-" + app + ".json")
            status = self._read_json(status_path) if status_path.exists() else {}
            if status.get("operationId") != operation or status.get("state") != "failed":
                self._atomic_json(
                    status_path,
                    {
                        "state": "failed",
                        "operationId": operation,
                        "message": "The host could not start the installer.",
                    },
                )
        finally:
            running.unlink(missing_ok=True)

    def _prepare_storage(self, request):
        if (
            set(request) != {"action", "operationId"}
            or not isinstance(request.get("operationId"), str)
            or not ID.fullmatch(request.get("operationId", ""))
        ):
            raise ValueError("Invalid storage preparation request")
        script = self.root / "storage_host.py"
        details = script.lstat()
        if script.is_symlink() or details.st_uid != 0 or details.st_mode & 0o022:
            raise ValueError("Storage controller ownership changed")
        running = self.updates / ("storage-running-" + request["operationId"] + ".json")
        os.replace(self.updates / "request.json", running)
        try:
            # PID1 starts the narrow reviewed installer outside this updater's
            # read-only filesystem sandbox. No browser-supplied command or path.
            self.command(
                "systemd-run",
                "--quiet",
                "--wait",
                "--collect",
                "--unit=mediahub-storage-install",
                "/usr/bin/python3",
                str(script),
                "--root",
                str(self.root),
                "--install",
            )
        finally:
            running.unlink(missing_ok=True)

    def process(self):
        if fcntl is None or not hasattr(os, "geteuid") or os.geteuid() != 0:
            raise ValueError("Host updater must run as root")
        self._directory(self.root)
        self._directory(self.updates, owner=10001)
        self._directory(self.updates / "staging", owner=10001)
        if self.root == Path("/") or self.root.is_symlink() or not self.compose.is_file():
            raise ValueError("Unsafe MediaHub root")
        self.backups.mkdir(mode=0o700, exist_ok=True)
        lock_path = self.updates / "host-updater.lock"
        with lock_path.open("a+") as lock:
            # Optional app preparation also holds this lock during image builds.
            # Keep the path-triggered request pending until its owner finishes.
            fcntl.flock(lock, fcntl.LOCK_EX)
            request_path = self.updates / "request.json"
            request_data = self._read_json(request_path, 65536) if request_path.exists() else {}
            if request_data.get("action") == "app_package":
                self._app_package(request_data)
                return
            if request_data.get("action") == "storage_prepare":
                self._prepare_storage(request_data)
                return
            if request_data.get("action") in ("maintenance", "maintenance-preview"):
                self._maintenance(request_data)
                return
            request, manifest, stage = self._validate_request()
            built_images = None
            for self.attempt in range(1, self.max_attempts + 1):
                retry, built_images = self._process_attempt(request, manifest, stage, built_images)
                if not retry:
                    break

    @staticmethod
    def _retryable(error):
        if isinstance(error, (HealthVerificationError, subprocess.SubprocessError, TimeoutError)):
            return True
        if isinstance(error, sqlite3.OperationalError):
            return getattr(error, "sqlite_errorcode", None) in (
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            )
        return isinstance(error, OSError) and error.errno in {
            errno.ENOENT,
            errno.EBUSY,
            errno.EAGAIN,
            errno.ETIMEDOUT,
            errno.ECONNRESET,
        }

    def _retry_notice(self):
        self.status(
            "building",
            60,
            f"Attempt {self.attempt}/{self.max_attempts} failed. "
            f"Retrying automatically ({self.attempt + 1}/{self.max_attempts}) in {10 * self.attempt} seconds",
        )
        self.sleep(10 * self.attempt)

    def _process_attempt(self, request, manifest, stage, built_images):
        backup = None
        services_stopped = False
        try:
            self.request = request
            self.operation = request["operationId"]
            self.target = request["toVersion"]
            source_mode = manifest.get("schemaVersion") in (2, 3)
            if self._embedded() and not source_mode:
                raise ValueError("The single-hub profile requires a source update")
            self.steps = [
                {"id": "download", "label": "Download verified release", "state": "complete"},
                {"id": "backup", "label": "Back up configuration", "state": "running"},
                {"id": "replace", "label": "Replace Core and Agent", "state": "pending"},
                {"id": "verify", "label": "Verify health or roll back", "state": "pending"},
            ]
            installed = self._trusted_file(self.installed_version, 128).strip()
            if request["fromVersion"] != installed:
                if not self._legacy_version_request(request, installed):
                    raise InstalledVersionError()
                self._append_log(
                    "Verified legacy Core version mismatch against the installed commit and running image"
                )
            if manifest.get("schemaVersion") == 3:
                previous_source = self.installed_source()
                previous_commit = (
                    previous_source.get("commit")
                    if previous_source.get("repository") == self._trusted_source()
                    else None
                )
                if request.get("fromCommit") != previous_commit:
                    raise ValueError("Installed commit does not match the update request")
                if manifest["source"]["commit"] == previous_commit:
                    raise ValueError("Source commit is already installed")
                if version_key(self.target) < version_key(installed):
                    raise ValueError("Source version must not downgrade")
            elif version_key(self.target) <= version_key(installed):
                raise ValueError("Update must move to a newer stable version")
            if source_mode:
                self._validate_source_manifest(manifest, request, stage)
                self.steps[0]["label"] = "Download verified source"
                self.steps.insert(
                    1, {"id": "build", "label": "Build on this server", "state": "running"}
                )
                self.steps[2]["state"] = "pending"
                if built_images is None:
                    built_images = self._build_source_images(stage, manifest)
                if self.changed_roles == ("core",):
                    self.steps[3]["label"] = "Replace Core; keep unchanged Agent"
                self.steps[1]["state"] = "complete"
                self.steps[2]["state"] = "running"
            else:
                trusted_repositories = self._trusted_policy()
                for role in ("core", "agent"):
                    repository = manifest["images"][role].partition("@")[0]
                    if repository != trusted_repositories[role]:
                        raise ValueError("Release image is outside the trusted repository")
            offset = 1 if source_mode else 0
            self.status("installing", 70, "Stopping changed services for a safe snapshot")
            compose = self._read_json(self.compose, 2 * 1024 * 1024)
            required = {"core", "proxy"} if self._embedded() else {"core", "agent"}
            if compose.get("name") != "mediahub-platform" or not required.issubset(
                compose.get("services", {})
            ):
                raise ValueError("Compose ownership validation failed")
            self._backup_preflight()
            services_stopped = True
            self._compose_command("stop", "-t", "30", *self.changed_roles, capture=False)
            backup_destination = self.backups / (
                self.operation if self.attempt == 1 else f"{self.operation}-attempt-{self.attempt}"
            )
            self._copy_configuration(backup_destination)
            backup = backup_destination
            self.steps[1 + offset]["state"] = "complete"
            self.steps[2 + offset]["state"] = "running"
            self.status("installing", 72, "Applying images for changed services")
            for role in self.changed_roles:
                compose["services"][role]["image"] = (
                    built_images[role]
                    if built_images
                    else self._load_release_image(role, stage, manifest)
                )
                compose["services"][role].pop("build", None)
                compose["services"][role]["pull_policy"] = "never"
            self._atomic_json(self.compose, compose, uid=0, gid=0)
            if "agent" in self.changed_roles:
                self._compose_command("up", "-d", "--no-deps", "agent", capture=False)
            if not self._embedded():
                self._wait("agent")
            self._compose_command("up", "-d", "--no-deps", "core", capture=False)
            self.steps[2 + offset]["state"] = "complete"
            self.steps[-1]["state"] = "running"
            self.status("verifying", 90, "Verifying the updated MediaHub services")
            self._wait("core", health=True)
            if self.pending_build_cache is not None:
                self._atomic_json(
                    self.root / "agent-build-cache.json",
                    self.pending_build_cache,
                    uid=0,
                    gid=0,
                )
            self._atomic_text(self.installed_version, self.target)
            if source_mode:
                self.write_installed_source(manifest["source"])
            self.steps[-1]["state"] = "complete"
            self.status("succeeded", 100, f"MediaHub {self.target} installed successfully")
            self._cleanup_after_success(stage)
            return False, built_images
        except Exception as error:
            self._record_failure(error)
            retry = self.attempt < self.max_attempts and self._retryable(error)
            if not services_stopped:
                if retry:
                    self._retry_notice()
                    return True, built_images
                for step in self.steps:
                    if step["state"] == "running":
                        step["state"] = "error"
                self.status(
                    "failed",
                    100,
                    str(error)
                    if isinstance(error, (BuildSpaceError, InstalledVersionError))
                    else "Update was rejected before any running service was changed",
                )
                return False, built_images
            try:
                self.steps[-1]["state"] = "running"
                self.status("rolling_back", 95, "Update failed; restoring the previous version")
                if backup and backup.is_dir():
                    self._restore_configuration(backup)
                elif services_stopped:
                    if "agent" in self.changed_roles:
                        self._compose_command("up", "-d", "--no-deps", "agent", capture=False)
                    if not self._embedded():
                        self._wait("agent")
                    self._compose_command("up", "-d", "--no-deps", "core", capture=False)
                    self._wait("core", health=True)
                self.steps[-1]["state"] = "complete"
                if retry:
                    self._retry_notice()
                    return True, built_images
                self.status(
                    "rolled_back", 100, "Update failed and the previous version was restored"
                )
                return False, built_images
            except Exception:
                self.steps[-1]["state"] = "error"
                self.status(
                    "failed",
                    100,
                    "Update and automatic rollback failed; administrator recovery is required",
                )
                raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default="/opt/mediahub")
    parser.add_argument(
        "--cleanup-preview",
        action="store_true",
        help="List exact unused owned helper images without deleting anything",
    )
    args = parser.parse_args()
    root = Path(args.root)
    if not root.is_absolute() or root == Path("/") or ".." in root.parts:
        raise ValueError("Use a bounded absolute MediaHub root")
    updater = HostUpdater(root)
    if args.cleanup_preview:
        print(json.dumps({"helperImages": updater.cleanup_preview(), "dryRun": True}, indent=2))
    else:
        updater.process()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError, json.JSONDecodeError):
        print("MediaHub host update failed; inspect the protected status file", file=sys.stderr)
        raise SystemExit(1)
