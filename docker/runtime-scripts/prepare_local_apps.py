"""Install/update bundled first-party app prerequisites without deleting data.

Host-only entrypoint. Inputs are the approved Hub root and LAN IPv4 address,
never Docker specs or paths received from an HTTP caller. Apps already stopped
or removed remain stopped; only previously running owned services are resumed.
"""

import argparse
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from platform_update_host import HostUpdater
from prepare_managed_install import prepare

SOURCE = Path(__file__).resolve().parents[1]


def run(*args, env=None):
    return (
        subprocess.check_output(list(map(str, args)), env=env, stderr=subprocess.PIPE)
        .decode()
        .strip()
    )


def private(path, content, uid=0, gid=0):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("Unsafe app metadata path")
    if not path.exists():
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(content)
        os.chown(path, uid, gid)


def bundle_root(source):
    # Checkout layout remains compatible with old source archive allowlists;
    # the image places the same reviewed files at /app/bundled.
    return source / "docker/bundled" if (source / "docker/bundled").is_dir() else source / "bundled"


def configure_vpn_tun(cfg):
    """Backfill the same narrow device mapping used by fresh runtime Compose."""
    app = cfg["services"]["app"]
    devices = []
    for item in app.get("devices", []):
        if isinstance(item, str):
            parts = item.split(":")
            source, target = parts[0], parts[1] if len(parts) > 1 else parts[0]
        else:
            source, target = item.get("source"), item.get("target")
        if target == "/dev/net/tun":
            if source != "/dev/net/tun":
                raise ValueError("Existing MediaVPN TUN mapping has an unexpected source")
            continue
        devices.append(item)
    devices.append({"source": "/dev/net/tun", "target": "/dev/net/tun", "permissions": "rwm"})
    app["devices"] = devices


def fingerprint(source=SOURCE):
    files = sorted(p for p in bundle_root(source).rglob("*") if p.is_file())
    # Preparation-only fixes must run even when the bundled app source is unchanged.
    files += [
        p
        for p in (
            source / "scripts/prepare_local_apps.py",
            source / "scripts/prepare_managed_install.py",
            source / "scripts/platform_update_host.py",
            source / "scripts/storage_host.py",
            *(
                source / "scripts" / name
                for name in (
                    "app_package_host.py",
                    "app_package_fetch.py",
                    "app-package-releases.json",
                )
            ),
            source / "scripts/app_storage_host.py",
        )
        if p.is_file()
    ]
    return hashlib.sha256(
        b"".join(
            p.relative_to(source).as_posix().encode()
            + b"\0"
            + p.read_bytes().replace(b"\r\n", b"\n")
            for p in files
        )
    ).hexdigest()


def refresh_host_updater(root, source):
    """Upgrade the owned one-shot helper while holding the host updater lock."""
    target = root / "platform_update_host.py"
    reviewed = source / "scripts/platform_update_host.py"
    if not target.exists():
        return  # The fresh installer writes its reviewed helper after app preparation.
    if not reviewed.is_file() or reviewed.is_symlink() or target.is_symlink():
        raise ValueError("Reviewed host updater source is unavailable")
    info = target.stat()
    if os.name == "posix" and (info.st_mode & 0o022 or info.st_uid != 0):
        raise ValueError("Host updater ownership changed")
    content = reviewed.read_bytes()
    if len(content) > 2 * 1024 * 1024:
        raise ValueError("Host updater source exceeds its limit")
    compile(content, str(reviewed), "exec")
    if target.read_bytes() != content:
        backup = root / "updates/platform_update_host.previous.py"
        if backup.is_symlink():
            raise ValueError("Unsafe host updater backup")
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(target, backup)
        backup.chmod(0o600)
        descriptor, temporary = tempfile.mkstemp(prefix=".host-updater-", dir=root)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o700)
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    on_host = os.environ.get("MEDIAHUB_DEPENDENCY_CONTAINER") != "1"
    if on_host:
        HostUpdater(root).install_cleanup_access()
    capabilities = root / "updates/host-capabilities.json"
    if capabilities.is_symlink():
        raise ValueError("Unsafe host capability metadata")
    value = json.loads(capabilities.read_text()) if capabilities.exists() else {}
    # The reviewed helper supplies the preview on both installation paths.
    # Only an actual host run can grant access to the package cache.
    value.update(ownedHelperCleanup=True, maintenance=True, maintenanceReview=True)
    if on_host:
        value["cacheCleanup"] = True
    descriptor, temporary = tempfile.mkstemp(prefix=".capabilities-", dir=capabilities.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream)
        os.chmod(temporary, 0o644)
        os.replace(temporary, capabilities)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def prepare_vpn_helpers(context, root):
    """Prepare native gateway dependencies without starting any provider or app."""
    definitions = (
        ("relay", "relay_image", ("Dockerfile", "runtime.py"), "org.mediahub.vpn.relay-source"),
        (
            "gateway",
            "gateway_image",
            ("Dockerfile", "config.py", "observer.py", "natpmp.py", "plex_port.py"),
            "org.mediahub.gateway.source",
        ),
    )
    images = {}
    for kind, folder, names, label in definitions:
        source = context / "mediavpn" / folder
        if not source.is_dir():
            # Older reviewed bundles only included the relay; never invent sources.
            continue
        if kind == "relay" and (source / "plex_forward.py").is_file():
            names = (*names, "plex_forward.py")
        digest = hashlib.sha256(
            b"".join((source / name).read_bytes().replace(b"\r\n", b"\n") for name in names)
        ).hexdigest()
        tag = "mediahub-vpn-relay:1" if kind == "relay" else "mediahub-web-gateway:" + digest[:16]
        inspected = None
        try:
            inspected = json.loads(run("docker", "image", "inspect", tag))[0]
        except subprocess.CalledProcessError:
            pass
        if inspected and not inspected.get("Config", {}).get("Labels", {}).get(label):
            raise ValueError("VPN helper image ownership could not be verified")
        if not inspected or inspected["Config"]["Labels"][label] != digest:
            run(
                "docker",
                "build",
                "--pull",
                "--label",
                label + "=" + digest,
                "--label",
                "org.mediahub.managed-component=vpn-" + kind,
                "--tag",
                tag,
                str(source),
            )
            inspected = json.loads(run("docker", "image", "inspect", tag))[0]
        if (
            not re.fullmatch(r"sha256:[a-f0-9]{64}", inspected.get("Id", ""))
            or inspected.get("Config", {}).get("Labels", {}).get(label) != digest
        ):
            raise ValueError("VPN helper image could not be verified after preparation")
        images[kind] = inspected["Id"]
    if images:
        provider = "qmcgaw/gluetun:v3.40.0"
        run("docker", "pull", provider)
        inspected = json.loads(run("docker", "image", "inspect", provider))[0]
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", inspected.get("Id", "")) or not any(
            re.fullmatch(r"(?:docker.io/)?qmcgaw/gluetun@sha256:[a-f0-9]{64}", ref)
            for ref in inspected.get("RepoDigests", [])
        ):
            raise ValueError("The VPN provider image publisher could not be verified")
        images["provider"] = inspected["Id"]
        path = root / "local-apps/vpn-helper-images.json"
        previous = json.loads(path.read_text()) if path.exists() else {}
        private(path, "{}")
        previous_ids = list(dict.fromkeys(previous.get("images", {}).values()))
        path.write_text(json.dumps({"images": images, "previousImages": previous_ids}))
    return images


def tls_permissions(tls, uid, gid):
    if tls.is_symlink() or not tls.is_dir():
        raise ValueError("Unsafe app TLS directory")
    for name in ("cert.pem", "key.pem"):
        path = tls / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("Incomplete app TLS identity; no key was replaced")
    tls.chmod(0o700)
    os.chown(tls, uid, gid)
    for name in ("cert.pem", "key.pem"):
        path = tls / name
        path.chmod(0o600)
        os.chown(path, uid, gid)


def certificate(root, folder, lan):
    tls = folder / "tls"
    uid = 0 if folder.name == "mediavpn" else 1000
    if (tls / "cert.pem").exists() and (tls / "key.pem").exists():
        tls_permissions(tls, uid, uid)
        return
    if tls.exists() and list(tls.iterdir()):
        raise ValueError("Incomplete app TLS identity; repair it without replacing keys")
    tls.mkdir(mode=0o700, exist_ok=True)
    os.chown(tls, uid, uid)
    extension = folder / "certificate.ext"
    private(
        extension,
        "subjectAltName=IP:"
        + lan
        + ",IP:127.0.0.1\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n",
    )
    run(
        "openssl",
        "req",
        "-new",
        "-newkey",
        "rsa:3072",
        "-nodes",
        "-subj",
        "/CN=MediaHub " + folder.name,
        "-keyout",
        tls / "key.pem",
        "-out",
        folder / "certificate.csr",
    )
    run(
        "openssl",
        "x509",
        "-req",
        "-in",
        folder / "certificate.csr",
        "-CA",
        root / "authority/ca.pem",
        "-CAkey",
        root / "authority/ca.key",
        "-set_serial",
        str(secrets.randbits(120)),
        "-days",
        "365",
        "-extfile",
        extension,
        "-out",
        tls / "cert.pem",
    )
    tls_permissions(tls, uid, uid)


def repair_tls_permissions(folder, cfg):
    kind = folder.name
    service = cfg["services"].get("sso-proxy" if kind == "mediavpn" else "app", {})
    mounts = [
        v
        for v in service.get("volumes", [])
        if isinstance(v, dict) and v.get("target") == "/app-tls"
    ]
    if not mounts:
        return  # Legacy/custom setups without a managed TLS bind keep their own identity.
    tls = folder / "tls"
    if len(mounts) != 1 or mounts[0].get("type") != "bind" or mounts[0].get("source") != str(tls):
        raise ValueError("Managed app TLS mount ownership changed")
    user = str(service.get("user") or ("0:0" if kind == "mediavpn" else "1000:1000"))
    user = {"root": "0:0", "mediaseed": "1000:1000"}.get(user, user)
    parts = user.split(":")
    if len(parts) > 2 or not all(part.isdigit() for part in parts):
        raise ValueError("App TLS consumer needs an explicit numeric user")
    uid, gid = int(parts[0]), int(parts[-1])
    tls_permissions(tls, uid, gid)
    # Traefik does not reload certificates merely because file ownership changed.
    # Compose must recreate a running consumer once for this migration.
    service.setdefault("labels", {})["org.mediahub.tls.identity"] = (
        "owner-v1-"
        + str(uid)
        + "-"
        + str(gid)
        + "-"
        + hashlib.sha256((tls / "cert.pem").read_bytes()).hexdigest()
    )


def hub_browser_origin(hub_compose, lan):
    env = hub_compose["services"]["core"].get("environment", {})
    value = (
        env.get("MEDIAHUB_PUBLIC_URL")
        or env.get("MEDIAHUB_BASE_URL")
        or "https://" + lan + ":18765"
    )
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or any(ord(c) < 33 for c in value)
        or "\\" in value
    ):
        raise ValueError("Managed app browser login requires a configured HTTPS hub origin")
    _ = parsed.port
    return value.rstrip("/")


def read_mount_snapshot(root, configured):
    snapshot_path = Path(configured)
    # Host provisioning and the dependency container have different views of the same read-only evidence.
    if snapshot_path.parent == Path("/host-evidence") and not snapshot_path.exists():
        compose = json.loads((root / "compose.json").read_text())
        services = compose["services"]
        runtime = services.get("agent", services["core"])
        sources = [
            v.rsplit(":", 2)[0]
            for v in runtime.get("volumes", [])
            if isinstance(v, str) and v.endswith(":/host-evidence:ro")
        ]
        if len(sources) != 1 or not Path(sources[0]).is_absolute():
            raise ValueError("Media storage evidence mount is missing")
        snapshot_path = Path(sources[0]) / snapshot_path.name
    return json.loads(snapshot_path.read_text())


def approved_media_storage(root):
    """Read only the administrator's host policy; verify the live mount identity."""
    path = root / "agent/container-apps.json"
    if not path.exists():
        return []  # Standalone installations keep their existing local volume.
    policy = json.loads(path.read_text())
    snapshot = read_mount_snapshot(root, policy["hostMountSnapshot"])
    required = policy.get("requiredMounts", {})
    uuids = policy.get("requiredFilesystemUuids", {})
    if (
        snapshot.get("scope") != "host-mount-namespace"
        or snapshot.get("available") is not True
        or not 0 <= time.time() - snapshot["observedAt"] <= 30
        or not (required or uuids)
    ):
        raise ValueError("Media storage mount evidence unavailable")
    for field, requirements in (("source", required), ("uuid", uuids)):
        for mount, expected in requirements.items():
            rows = [r for r in snapshot["mounts"] if r.get("path") == mount]
            if (
                len(rows) != 1
                or rows[0].get(field) != expected
                or "ro" in rows[0].get("options", [])
            ):
                raise ValueError("Media storage mount identity changed")
    markers = policy.get("storageMarkers", {})
    if not markers or any(Path(p).read_text().strip() != value for p, value in markers.items()):
        raise ValueError("Media storage marker changed")
    approved = dict(policy.get("storage", {}))
    # Older installers omitted Other from the app policy, although the user
    # had already approved it for Plex on the same verified media filesystem.
    legacy_path = root / "agent/plex-install.json"
    if not any(v.get("kind") == "other" for v in approved.values()) and legacy_path.is_file():
        legacy = json.loads(legacy_path.read_text())
        other = {
            k: v
            for k, v in legacy.get("storage", {}).items()
            if v.get("kind") == "other" and k not in approved
        }
        if other:
            for field in (
                "hostMountSnapshot",
                "requiredMounts",
                "requiredFilesystemUuids",
                "storageMarkers",
            ):
                if legacy.get(field, {}) != policy.get(field, {}):
                    raise ValueError("Other media requires matching approved storage identity")
            approved.update(other)
    locations = []
    for identifier, value in approved.items():
        if value.get("kind") not in {"movies", "tv", "downloads", "other"}:
            continue
        if (
            not identifier.isascii()
            or not identifier.replace("-", "").isalnum()
            or identifier == "local"
        ):
            raise ValueError("Invalid storage identifier")
        source = Path(value["path"])
        if (
            not source.is_absolute()
            or source.resolve(strict=True) != source
            or not source.is_dir()
            or not any(source.is_relative_to(Path(p)) for p in set(required) | set(uuids))
        ):
            raise ValueError("Unapproved media storage directory")
        locations.append(
            {
                "id": identifier,
                "label": value["label"],
                "path": "/downloads/media/" + identifier,
                "source": str(source),
            }
        )
    return locations


def retained_media_storage(root, locations):
    """Keep extra seeding roots already approved by both owned MediaSeed services."""
    saved = root / "local-apps/mediaseed/compose.json"
    if not saved.is_file():
        return locations
    cfg = json.loads(saved.read_text())
    if cfg.get("name") != "mediahub-mediaseed":
        raise ValueError("MediaSeed storage ownership changed")
    services = cfg["services"]
    previous = json.loads(
        services["app"].get("environment", {}).get("MEDIASEED_STORAGE_ROOTS", "[]")
    )
    known = {row["id"] for row in locations}
    extras = [
        row for row in previous if row["id"] not in known and not row["id"].startswith("nas-")
    ]
    if not extras:
        return locations
    policy = json.loads((root / "agent/container-apps.json").read_text())
    roots = set(policy.get("requiredMounts", {})) | set(policy.get("requiredFilesystemUuids", {}))
    retained = list(locations)
    for row in extras:
        identifier = row["id"]
        target = "/downloads/media/" + identifier
        if (
            not re.fullmatch(r"[A-Za-z0-9-]{1,64}", identifier)
            or row.get("path") != target
            or identifier in known
        ):
            raise ValueError("Invalid retained media storage identifier")
        mounts = []
        for service in ("app", "qbittorrent"):
            matches = [
                v
                for v in services.get(service, {}).get("volumes", [])
                if isinstance(v, dict) and v.get("target") == target
            ]
            if (
                len(matches) != 1
                or matches[0].get("type") != "bind"
                or matches[0].get("read_only", False)
            ):
                raise ValueError("Retained media storage requires matching writable owned binds")
            mounts.append(matches[0]["source"])
        source = Path(mounts[0])
        if (
            mounts[0] != mounts[1]
            or not source.is_absolute()
            or source.resolve(strict=True) != source
            or not source.is_dir()
            or not any(source.is_relative_to(Path(base)) for base in roots)
        ):
            raise ValueError("Retained media storage is outside verified host storage")
        retained.append(
            {"id": identifier, "label": row["label"], "path": target, "source": str(source)}
        )
        known.add(identifier)
    return retained


def owned_local_image(image, before, project, service):
    """Pin installed local helper images; they are not registry downloads."""
    if not (
        image.startswith("mediahub-")
        and "/" not in image
        or re.fullmatch(r"sha256:[a-f0-9]{64}", image)
    ):
        return None
    owners = [
        row
        for row in before
        if row.get("Config", {}).get("Labels", {}).get("com.docker.compose.project") == project
        and row["Config"]["Labels"].get("com.docker.compose.service") == service
    ]
    if len(owners) != 1:
        raise ValueError("Local helper image requires an existing owned service")
    owner = owners[0]
    if image not in (owner.get("Image"), owner["Config"].get("Image")):
        raise ValueError("Local helper image reference changed")
    inspected = json.loads(run("docker", "image", "inspect", image))[0]
    identifier = inspected.get("Id", "")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", identifier) or owner.get("Image") != identifier:
        raise ValueError("Local helper image identity changed")
    return identifier


def configure_media_storage(cfg, locations):
    previous = json.loads(
        cfg["services"]["app"].get("environment", {}).get("MEDIASEED_STORAGE_ROOTS", "[]")
    )
    public = [{k: row[k] for k in ("id", "label", "path")} for row in locations]
    public += [row for row in previous if row["id"].startswith("nas-")]
    cfg["services"]["app"].setdefault("environment", {})["MEDIASEED_STORAGE_ROOTS"] = json.dumps(
        public
    )
    for service in ("app", "qbittorrent"):
        if service not in cfg["services"]:
            if locations:
                raise ValueError("MediaSeed storage requires its owned torrent service")
            continue
        values = cfg["services"][service]
        volumes = values.setdefault("volumes", [])
        for row in locations:
            target = row["path"]
            existing = [v for v in volumes if isinstance(v, dict) and v.get("target") == target]
            if existing and (
                len(existing) != 1
                or existing[0].get("source") != row["source"]
                or existing[0].get("type") != "bind"
            ):
                raise ValueError("MediaSeed storage mount ownership changed")
            if not existing:
                volumes.append(
                    {
                        "type": "bind",
                        "source": row["source"],
                        "target": target,
                        "read_only": False,
                        "bind": {"create_host_path": False},
                    }
                )
        # Both consumers use gid 1000. Host permissions are never changed here.


def idle_conversion_queue(folder, cfg):
    """Only update an explicitly installed converter with the approved private bind."""
    worker = cfg["services"]["conversion-worker"]
    if (
        worker.get("labels", {}).get("org.mediahub.package") != "org.mediahub.mediaseed-converter"
        or "build" in worker
    ):
        raise ValueError("Unrecognized conversion worker; preserve its existing configuration")
    queue = folder / "conversion-state"
    if queue.resolve() != queue or not queue.is_dir():
        raise ValueError("Restore the owned conversion queue before updating MediaSeed")
    for service in (worker, cfg["services"]["app"]):
        mounts = [
            m
            for m in service.get("volumes", [])
            if isinstance(m, dict) and m.get("target") == "/conversion"
        ]
        if (
            len(mounts) != 1
            or mounts[0].get("type") != "bind"
            or mounts[0].get("source") != str(queue)
            or mounts[0].get("read_only")
        ):
            raise ValueError("Conversion queue ownership changed")
    for request in queue.glob("*.request.json"):
        identifier = request.name.removesuffix(".request.json")
        if not re.fullmatch("[0-9a-f]{32}", identifier) or request.is_symlink():
            raise ValueError("Unrecognized conversion request")
        status = queue / (identifier + ".status.json")
        if (
            status.is_symlink()
            or not status.is_file()
            or json.loads(status.read_text()).get("state") not in {"ready", "error", "cancelled"}
        ):
            raise ValueError("Wait for queued or active conversions to finish and retry MediaSeed")
    heartbeat = queue / "worker.json"
    if heartbeat.is_symlink():
        raise ValueError("Invalid conversion worker status")
    return queue


def stage_converter(folder, cfg, before, context, commit):
    """Reuse the installed encoder runtime. Only replace reviewed Python code."""
    if "conversion-worker" not in cfg["services"]:
        return None
    if not re.fullmatch("[a-f0-9]{40}", commit) or cfg.get("name") != "mediahub-mediaseed":
        raise ValueError("Expected an approved MediaSeed release")
    queue = idle_conversion_queue(folder, cfg)
    worker = cfg["services"]["conversion-worker"]
    identity = owned_local_image(worker["image"], before, cfg["name"], "conversion-worker")
    if not identity or not any(
        row.get("Image") == identity
        and row["Config"]["Labels"].get("org.mediahub.package")
        == "org.mediahub.mediaseed-converter"
        and row["Config"]["Labels"].get("com.docker.compose.service") == "conversion-worker"
        for row in before
    ):
        raise ValueError("Expected an installed MediaSeed encoder")
    image = "mediahub-mediaseed-converter:source-" + commit[:16]
    if worker["image"] == image:
        return None
    source = context / "mediaseed"
    if not (source / "conversion_worker.py").is_file() or source.resolve() != source:
        raise ValueError("The selected release has no verified conversion worker")
    base = "mediahub-mediaseed-converter:verified-" + identity[7:31]
    run("docker", "image", "tag", identity, base)
    with tempfile.TemporaryDirectory() as work:
        staging = Path(work)
        for file in source.rglob("*.py"):
            if file.resolve() != file or not file.is_file():
                raise ValueError("Invalid converter source")
            target = staging / file.relative_to(context)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(file, target)
        (staging / "Dockerfile").write_text(
            "FROM " + base + "\nCOPY --chmod=755 mediaseed /app/mediaseed\n"
        )
        run("docker", "build", "--pull=false", "--network", "none", "-t", image, staging)
    run(
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--entrypoint",
        "python",
        image,
        "-B",
        "-c",
        "import mediaseed.conversion_worker, mediaseed.conversion_audio",
    )
    worker["image"] = image
    return queue


def verify_converter(queue, after, timeout=60):
    deadline = time.monotonic() + timeout
    while True:
        path = queue / "worker.json"
        if path.is_file() and not path.is_symlink():
            heartbeat = json.loads(path.read_text())
            if (
                heartbeat.get("at", 0) > after
                and heartbeat.get("ready") is True
                and "conversion-audio-v2" in heartbeat.get("capabilities", [])
            ):
                return
        if time.monotonic() >= deadline:
            raise ValueError("Encoder readiness check failed. Check GPU access and retry MediaSeed")
        time.sleep(1)


def reuse_client_init_image(cfg):
    """Fresh and older Compose configurations share the selected MediaSeed image."""
    services = cfg["services"]
    image = services["app"].get("image")
    if not image or "client-init" not in services:
        raise ValueError("MediaSeed app image and client initialization service are required")
    services["client-init"]["image"] = image
    services["client-init"].pop("build", None)


def build_app_images(command, cfg, kind, context, root):
    """Build the selected app once; initialization consumes its verified local image."""
    if kind == "mediaseed":
        reuse_client_init_image(cfg)
    run(*command, "build", "app")
    if kind == "mediavpn":
        prepare_vpn_helpers(context, root)
    else:
        # Existing configuration/secrets are checked idempotently by client_init.
        run(*command, "run", "--rm", "--no-deps", "--pull", "never", "client-init")


def prepare_host_metrics(root, compose, host=Path("/"), *, command=run):
    """Backfill an isolated read-only sampler without recreating Core or apps."""
    core = compose["services"]["core"]
    sources = [host / "proc/meminfo", host / "proc/stat", host / "sys/fs/cgroup"]
    # In the dependency container these exact host paths are mounted under /host.
    available = (
        all(p.exists() for p in sources)
        if host != Path("/")
        else (Path("/host/meminfo").is_file() or all(p.exists() for p in sources))
    )
    if not available:
        return
    folder = root / "host-metrics"
    output = root / "data/host-metrics"
    for directory in [folder, output]:
        if directory.is_symlink() or directory.resolve() != directory:
            raise ValueError("Unsafe host metrics directory")
    folder.mkdir(mode=0o700, exist_ok=True)
    output.mkdir(mode=0o750, exist_ok=True)
    os.chown(output, 10001, 10001)
    service = {
        "image": core["image"],
        "user": "10001:10001",
        "entrypoint": ["python", "-m", "mediahub.host_metrics"],
        "network_mode": "none",
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "restart": "unless-stopped",
        "mem_limit": "64m",
        "memswap_limit": "64m",
        "healthcheck": {"disable": True},
        "volumes": [
            "/proc/meminfo:/host/meminfo:ro",
            "/proc/stat:/host/stat:ro",
            "/sys/fs/cgroup:/host/cgroup:ro",
            {
                "type": "bind",
                "source": "/etc/os-release",
                "target": "/host/os-release",
                "read_only": True,
                "bind": {"create_host_path": False},
            },
            str(output) + ":/output",
        ],
        "logging": {"driver": "none"},
    }
    path = folder / "compose.json"
    if path.is_symlink():
        raise ValueError("Unsafe host metrics Compose file")
    config = {"name": "mediahub-host-metrics", "services": {"sampler": service}}
    if path.exists():
        previous = json.loads(path.read_text())
        if previous.get("name") != config["name"]:
            raise ValueError("Host metrics ownership changed")
    path.write_text(json.dumps(config, indent=2))
    command("docker", "compose", "-f", path, "up", "-d", "--no-build", "--pull", "never")


def prepare_storage_host(root, lan, source, locations):
    """Stage root-owned reviewed code; the host updater installs its system service."""
    reviewed = source / "scripts/storage_host.py"
    if not reviewed.is_file():
        return
    target = root / "storage_host.py"
    if reviewed.is_symlink() or target.is_symlink():
        raise ValueError("Unsafe storage controller path")
    content = reviewed.read_bytes()
    module = reviewed.with_name("app_storage_host.py")
    module_content = module.read_bytes()
    module_target = target.with_name("app_storage_host.py")
    if module.is_symlink() or module_target.is_symlink():
        raise ValueError("Unsafe app storage controller path")
    compile(module_content, str(module), "exec")
    module_target.write_bytes(module_content)
    module_target.chmod(0o700)
    os.chown(module_target, 0, 0)
    compile(content, str(reviewed), "exec")
    target.write_bytes(content)
    target.chmod(0o700)
    os.chown(target, 0, 0)
    agent_folder = root / "agent"
    if agent_folder.is_dir():
        lock_path = agent_folder / "app-storage.lock"
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o640)
        with os.fdopen(descriptor, "a+") as lock:
            if (
                os.fstat(lock.fileno()).st_uid != os.geteuid()
                or os.fstat(lock.fileno()).st_nlink != 1
            ):
                raise ValueError("App storage lock ownership changed")
            os.fchmod(lock.fileno(), 0o640)
            os.chown(lock_path, 0, 10001)
    policy_path = root / "agent/container-apps.json"
    approved = json.loads(policy_path.read_text()) if policy_path.exists() else {}
    required = approved.get("requiredMounts", {})
    snapshot = (
        read_mount_snapshot(root, approved["hostMountSnapshot"])
        if approved.get("hostMountSnapshot")
        else {}
    )
    evidence = {row["path"]: row.get("source") for row in snapshot.get("mounts", [])}
    roots = []
    for location in locations:
        parents = [
            path
            for path in set(required) | set(approved.get("requiredFilesystemUuids", {}))
            if Path(location["source"]).is_relative_to(path)
        ]
        if not parents:
            continue
        mount = max(parents, key=len)
        roots.append(
            {
                **location,
                "mountTarget": mount,
                "mountSource": required.get(mount) or evidence.get(mount),
                "markers": {
                    p: v
                    for p, v in approved.get("storageMarkers", {}).items()
                    if Path(p).is_relative_to(mount)
                },
            }
        )
    # Offer each verified media mount itself, independently of app folder mappings.
    # Never infer a common ancestor or expose the host's root filesystem.
    mounts = {row["mountTarget"] for row in roots}
    for mount in sorted(mounts):
        evidence_row = next(row for row in roots if row["mountTarget"] == mount)
        path = Path(mount)
        if (
            mount == "/"
            or not evidence_row["mountSource"]
            or not evidence_row["markers"]
            or not path.is_dir()
            or path.resolve(strict=True) != path
        ):
            continue
        identifier = "media-root-" + hashlib.sha256(mount.encode()).hexdigest()[:16]
        if any(row["id"] == identifier for row in roots):
            raise ValueError("Storage root identifier conflicts with an existing folder")
        roots.append(
            {
                "id": identifier,
                "label": "Main folder (all subfolders)",
                "path": mount,
                "source": mount,
                "mountTarget": mount,
                "mountSource": evidence_row["mountSource"],
                "markers": evidence_row["markers"],
            }
        )
    policy = root / "storage-policy.json"
    if policy.is_symlink():
        raise ValueError("Unsafe storage policy")
    policy.write_text(json.dumps({"lan": lan, "locations": roots}))
    policy.chmod(0o600)
    os.chown(policy, 0, 0)
    capabilities = root / "updates/host-capabilities.json"
    if capabilities.is_symlink():
        raise ValueError("Unsafe host capability metadata")
    value = json.loads(capabilities.read_text()) if capabilities.exists() else {}
    for name in ("app_package_host.py", "app_package_fetch.py", "app-package-releases.json"):
        package_source = source / "scripts" / name
        if not package_source.is_file() or package_source.is_symlink():
            break
        fd, temporary = tempfile.mkstemp(prefix=".app-package-", dir=root)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(package_source.read_bytes())
            os.chmod(temporary, 0o600)
            os.replace(temporary, root / name)
        finally:
            Path(temporary).unlink(missing_ok=True)
    else:
        value["publicAppPackages"] = True
        value["signedAppCatalog"] = True
    value["storageController"] = True
    value["storageControllerRevision"] = hashlib.sha256(content + module_content).hexdigest()
    capabilities.write_text(json.dumps(value))
    capabilities.chmod(0o644)
    os.chown(capabilities, 0, 0)


def provision(
    root,
    lan,
    source=SOURCE,
    *,
    app=None,
    app_source=None,
    app_commit=None,
    app_repository=None,
    host_only=False,
):
    if app not in {None, "mediaseed", "mediavpn"}:
        raise ValueError("Unsupported independent app")
    if app and (not app_source or not re.fullmatch(r"[a-f0-9]{40}", app_commit or "")):
        raise ValueError("Independent app requires pinned source")
    if app:
        expected = root / "data/app-updates"
        if app_source.resolve() != app_source or not app_source.is_relative_to(expected):
            raise ValueError("Independent app source must be staged in the approved data directory")
    ip = ipaddress.ip_address(lan)
    if (
        ip.version != 4
        or not ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
    ):
        raise ValueError("Choose the approved private LAN IPv4 address")
    if root.resolve() != root or not (root / "compose.json").is_file():
        raise ValueError("Expected an existing owned MediaHub installation")
    hub_compose = json.loads((root / "compose.json").read_text())
    if hub_compose.get("name") != "mediahub-platform":
        raise ValueError("MediaHub installation ownership changed")
    refresh_host_updater(root, source)
    if not app:
        prepare_host_metrics(root, hub_compose)
    browser_origin = hub_browser_origin(hub_compose, lan)
    locations = retained_media_storage(root, approved_media_storage(root))
    if not app:
        prepare_storage_host(root, lan, source, locations)
        if host_only:
            # Core reads the policy at startup and prepares optional app recipes in the background.
            private(root / "data/managed-apps.json", "{}", 10001, 10001)
            return
    # Domain changes must invalidate the marker too, without changing internal API URLs.
    digest = hashlib.sha256(
        (
            fingerprint(source)
            + "\0"
            + browser_origin
            + "\0"
            + json.dumps(locations, sort_keys=True)
        ).encode()
    ).hexdigest()
    marker = root / "local-apps/source.json"
    if not app and marker.exists() and json.loads(marker.read_text()).get("fingerprint") == digest:
        return
    policy_path = root / "data/managed-apps.json"
    policy = json.loads(policy_path.read_text()) if policy_path.exists() else {}
    if set(policy) - {"org.mediahub.mediavpn", "org.mediahub.mediaseed"}:
        raise ValueError("Unknown managed app policy")
    projects = root / "local-apps"
    projects.mkdir(mode=0o700, exist_ok=True)
    vpn_data = projects / "mediavpn/data"
    vpn_data.mkdir(mode=0o700, parents=True, exist_ok=True)
    token_path = vpn_data / "integrations/mediaseed.token"
    private(token_path, secrets.token_urlsafe(48))
    token = token_path.read_text().strip()
    management = vpn_data / "integrations/mediahub.token"
    private(management, secrets.token_urlsafe(48))
    management_copy = root / "data/app-integration/mediahub-vpn.token"
    private(management_copy, management.read_text(), 10001, 10001)
    if management_copy.read_text().strip() != management.read_text().strip():
        raise ValueError("Existing Hub management identities differ; no key was overwritten")
    for path, uid, gid in (
        (projects / "seed-auth/mediaseed.token", 1000, 1000),
        (root / "data/app-integration/mediaseed.token", 10001, 10001),
    ):
        private(path, token, uid, gid)
        os.chown(path.parent, uid, gid)
        if path.read_text().strip() != token:
            raise ValueError("Existing integration identities differ; no key was overwritten")
    for kind in (app,) if app else ("mediavpn", "mediaseed"):
        folder = projects / kind
        folder.mkdir(mode=0o700, exist_ok=True)
        context = folder / ("source-" + digest[:16])
        if app:
            context = folder / ("source-" + app_commit)
            shutil.copytree(app_source, context, dirs_exist_ok=True)
        else:
            shutil.copytree(bundle_root(source) / kind, context, dirs_exist_ok=True)
        package = "org.mediahub." + kind
        entry = policy.get(package)
        project = entry["project"] if entry else "mediahub-" + kind
        if project != "mediahub-" + kind:
            raise ValueError("Custom app projects require an explicit migration")
        ids = run(
            "docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=" + project
        ).split()
        before = json.loads(run("docker", "inspect", *ids)) if ids else []
        running = [
            row["Config"]["Labels"]["com.docker.compose.service"]
            for row in before
            if row["State"]["Running"]
        ]
        if before and not entry:
            raise ValueError("Existing app containers have no approved installation record")
        compose_path = folder / "compose.json"
        rebuilding = bool(app) or not compose_path.exists()
        if compose_path.exists():
            cfg = json.loads(compose_path.read_text())
            if cfg.get("name") != project:
                raise ValueError("App Compose ownership changed")
        else:
            certificate(root, folder, lan)
            env = dict(os.environ)
            prefix = kind.upper()
            env.update(
                {
                    prefix + "_BIND": lan,
                    prefix + "_BASE_URL": "https://"
                    + lan
                    + (":18803" if kind == "mediavpn" else ":18800"),
                    prefix + "_HUB_URL": "https://" + lan + ":18765",
                    prefix + "_HUB_CA_PATH": str(root / "trust/ca.pem"),
                    prefix + "_TLS_PATH": str(folder / "tls"),
                }
            )
            command = [
                "docker",
                "compose",
                "-p",
                project,
                "-f",
                str(context / "compose.yaml"),
                "-f",
                str(context / "compose.hub.yaml"),
            ]
            if kind == "mediavpn":
                command += ["-f", str(context / "compose.runtime.yaml")]
                env["MEDIAVPN_HOST_DATA"] = str(vpn_data)
            else:
                command += ["-f", str(context / "compose.vpn.yaml")]
                env.update(
                    MEDIASEED_VPN_URL="http://" + lan + ":18802",
                    MEDIASEED_VPN_TOKEN_PATH=str(projects / "seed-auth/mediaseed.token"),
                )
            cfg = json.loads(run(*command, "config", "--format", "json", env=env))
            # Copy static proxy routes into persistent host configuration. Build
            # sources are ephemeral; credentials and app volumes are not.
            if kind == "mediavpn":
                private(folder / "hub-proxy.yaml", (context / "hub-proxy.yaml").read_text())
                for volume in cfg["services"]["sso-proxy"].get("volumes", []):
                    if volume.get("target") == "/config/routes.yaml":
                        volume["source"] = str(folder / "hub-proxy.yaml")
            cfg["services"]["app"]["restart"] = "unless-stopped"
        cfg["services"]["app"].setdefault("environment", {})[kind.upper() + "_HUB_BROWSER_URL"] = (
            browser_origin
        )
        metadata = context / "pyproject.toml"
        if rebuilding and metadata.is_file():
            version = tomllib.loads(metadata.read_text())["project"]["version"]
            cfg["services"]["app"].setdefault("labels", {})["org.mediahub.app.version"] = version
        if kind == "mediavpn":
            configure_vpn_tun(cfg)
        repair_tls_permissions(folder, cfg)
        if kind == "mediaseed":
            configure_media_storage(cfg, locations)
        if app:
            cfg["services"]["app"].setdefault("labels", {}).update(
                {
                    "org.mediahub.app.commit": app_commit,
                    "org.mediahub.app.repository": app_repository,
                }
            )
        converter = (
            stage_converter(folder, cfg, before, context, app_commit)
            if app == "mediaseed"
            else None
        )
        for service, values in cfg["services"].items():
            if service == "conversion-worker" and kind == "mediaseed":
                continue
            if rebuilding and ("build" in values or (app and service in {"app", "client-init"})):
                values["build"] = {"context": str(context), "dockerfile": "Dockerfile"}
                values["image"] = (
                    "mediahub-" + kind + ":source-" + app_commit[:16]
                    if app
                    else "mediahub-" + kind + ":bundled-" + digest[:16]
                )
            elif "image" in values and rebuilding:
                local_image = owned_local_image(values["image"], before, project, service)
                if local_image:
                    values["image"] = local_image
                    continue
                run("docker", "pull", values["image"])
                image = json.loads(run("docker", "image", "inspect", values["image"]))[0]
                values["image"] = image["RepoDigests"][0]
        if kind == "mediaseed":
            reuse_client_init_image(cfg)
        if kind == "mediavpn":
            cfg["services"]["app"]["environment"]["MEDIAVPN_SHARED_ADDRESS"] = lan
            cfg["services"]["app"]["environment"]["MEDIAVPN_MEDIASEED_PROJECT"] = (
                "mediahub-mediaseed"
            )
            previous_storage = json.loads(
                cfg["services"]["app"]["environment"].get("MEDIAVPN_MEDIASEED_STORAGE", "[]")
            )
            cfg["services"]["app"]["environment"]["MEDIAVPN_MEDIASEED_STORAGE"] = json.dumps(
                locations + [row for row in previous_storage if row["id"].startswith("nas-")]
            )
        previous_compose = compose_path.read_text() if compose_path.exists() else None
        private(
            compose_path.with_suffix(
                ".before-" + (app_commit[:16] if app else digest[:16]) + ".json"
            ),
            previous_compose or json.dumps(cfg),
        )
        command = ["docker", "compose", "-p", project, "-f", str(compose_path)]
        try:
            if retained_media_storage(root, approved_media_storage(root)) != locations:
                raise ValueError("Approved media storage changed during preparation")
            compose_path.write_text(json.dumps(cfg))
            if rebuilding:
                build_app_images(command, cfg, kind, context, root)
            services = ["app", "sso-proxy"] if kind == "mediavpn" else ["app", "qbittorrent"]
            if converter:
                services.append("conversion-worker")
            running = [service for service in running if service in services]
            if converter:
                if "app" in running:
                    # Close the job intake window before the final queue check.
                    run(*command, "stop", "--timeout", "30", "app")
                idle_conversion_queue(folder, cfg)
            started = time.time()
            changed = not previous_compose or json.loads(previous_compose) != cfg
            if rebuilding or changed:
                run(*command, "up", "--no-start", "--no-build", "--no-deps", *services)
            if running and (rebuilding or changed):
                run(
                    *command,
                    "up",
                    "-d",
                    "--no-build",
                    "--no-deps",
                    "--wait",
                    "--wait-timeout",
                    "180",
                    *running,
                )
                if converter and "conversion-worker" in running:
                    verify_converter(converter, started)
        except (OSError, ValueError, subprocess.SubprocessError):
            if previous_compose:
                compose_path.write_text(previous_compose)
                if running:
                    run(*command, "up", "-d", "--no-build", "--no-deps", *running)
            raise
        if not entry:
            entry = {
                "installationId": secrets.token_hex(16),
                "project": project,
                "runtimeLabels": {"org.mediahub.mediavpn.owner": "mediavpn"}
                if kind == "mediavpn"
                else {"org.mediahub.mediavpn.seedbox": "mediaseed"},
            }
            if kind == "mediaseed":
                entry.update(
                    integrationUrl="http://" + lan + ":18802",
                    integrationTokenFile="/data/app-integration/mediaseed.token",
                )
            policy[package] = entry
        if kind == "mediavpn":
            entry["managementTokenFile"] = "/data/app-integration/mediahub-vpn.token"
    private(policy_path, "{}", 10001, 10001)
    policy_path.write_text(json.dumps(policy))
    prepare(
        policy_path,
        root / "data",
        Path("/data"),
        10001,
        10001,
        "org.mediahub." + app if app else None,
    )
    private(marker, "{}")
    if not app:
        marker.write_text(json.dumps({"fingerprint": digest}))


def configure_resource_limits(root, kind, parts):
    """Persist only logical limits in an already owned Compose project; do not restart."""
    if kind not in {"mediaseed", "mediavpn"} or root.resolve() != root:
        raise ValueError("Unsupported resource installation")
    policy = json.loads((root / "data/managed-apps.json").read_text())
    entry = policy["org.mediahub." + kind]
    if entry["project"] != "mediahub-" + kind:
        raise ValueError("Resource project ownership changed")
    path = root / "local-apps" / kind / "compose.json"
    if path.is_symlink():
        raise ValueError("Resource Compose file must not be a symlink")
    cfg = json.loads(path.read_text())
    if cfg.get("name") != entry["project"]:
        raise ValueError("Resource Compose ownership changed")
    mapping = (
        {"app": "app", "client": "qbittorrent"}
        if kind == "mediaseed"
        else {"app": "app", "proxy": "sso-proxy"}
    )
    if set(parts) != set(mapping):
        raise ValueError("Unexpected resource components")
    ids = run(
        "docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=" + entry["project"]
    ).split()
    rows = json.loads(run("docker", "inspect", *ids)) if ids else []
    for component, service in mapping.items():
        limits = parts[component]
        if set(limits) != {"memoryBytes", "cpuCores"}:
            raise ValueError("Unexpected resource fields")
        memory, cpu = limits["memoryBytes"], limits["cpuCores"]
        if memory is not None and (
            type(memory) is not int or not 64 * 1024**2 <= memory <= 4 * 1024**4
        ):
            raise ValueError("Invalid memory limit")
        if cpu is not None and (type(cpu) not in {int, float} or not 0.01 <= cpu <= 1024):
            raise ValueError("Invalid CPU limit")
        values = cfg["services"][service]
        existing = next(
            (
                row
                for row in rows
                if row.get("Config", {}).get("Labels", {}).get("com.docker.compose.service")
                == service
            ),
            None,
        )
        if not existing:
            raise ValueError("Owned resource container is unavailable")
        host = existing.get("HostConfig", {})
        if memory:
            values["mem_limit"] = memory
            swap = host.get("MemorySwap", 0)
            values["memswap_limit"] = (
                -1 if swap == -1 else memory + max(0, swap - host.get("Memory", 0))
            )
        else:
            values.pop("mem_limit", None)
            values.pop("memswap_limit", None)
        values.pop("cpus", None)
        if cpu:
            if host.get("NanoCpus", 0) > 0:
                values.pop("cpu_quota", None)
                values.pop("cpu_period", None)
                values["cpus"] = cpu
            else:
                values["cpu_period"] = host.get("CpuPeriod") or 100000
                values["cpu_quota"] = int(cpu * values["cpu_period"])
        else:
            values.pop("cpu_quota", None)
            values.pop("cpu_period", None)
    previous = path.with_suffix(".before-resources.json")
    private(previous, "{}")
    previous.write_bytes(path.read_bytes())
    temporary = path.with_suffix(".resources-pending.json")
    private(temporary, "{}")
    temporary.write_text(json.dumps(cfg))
    os.replace(temporary, path)


if __name__ == "__main__":
    import fcntl

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--lan-ip")
    parser.add_argument("--app", choices=["mediaseed", "mediavpn"])
    parser.add_argument("--app-source", type=Path)
    parser.add_argument("--app-commit")
    parser.add_argument("--app-repository")
    parser.add_argument("--resources-app", choices=["mediaseed", "mediavpn"])
    parser.add_argument("--resource-limits")
    args = parser.parse_args()
    with (args.root / "updates/host-updater.lock").open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if args.resources_app:
            configure_resource_limits(
                args.root, args.resources_app, json.loads(args.resource_limits)
            )
            raise SystemExit(0)
        address = args.lan_ip
        if not address:
            address = json.loads((args.root / "agent/container-apps.json").read_text())[
                "bindAddress"
            ]
        provision(
            args.root,
            address,
            app=args.app,
            app_source=args.app_source,
            app_commit=args.app_commit,
            app_repository=args.app_repository,
        )
