"""Owned Plex runtime provisioning with encrypted preferences and RAM-only secrets.

The installer accepts logical choices only. Host paths, identities and image
digests come from local operator policy, never from an HTTP caller.
"""

import asyncio
import contextlib
import hashlib
import io
import json
import re
import tarfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from uuid import uuid4

import httpx
from mediahub.apps.plex import PlexInstallRequest
from mediahub.apps.plex_image import package_version
from mediahub.errors import DomainError
from mediahub.secret_store import SecretStore

from agent.install_files import read_json, save_json
from agent.install_images import publisher_reference, pull_latest
from agent.nas_storage import storage_operation
from agent.plex_control import PlexMount, PlexPolicy
from agent.plex_install import PMS_ROOT, PlexInstallPolicy, installation_plan, temp_choices
from agent.plex_vpn import PlexVPN


class PlexRuntime:
    def __init__(self, control, install_policy_file, state_dir):
        self.control = control
        self.policy_file = install_policy_file
        self.state_dir = Path(state_dir)
        from agent.diagnostics import Diagnostics

        if self.control is not None:
            self.control.diagnostics = Diagnostics(self.state_dir, "plex")
        self.vault = SecretStore(self.state_dir / "plex-secrets")
        self.last_saved = None
        self.transcode_status = {"state": "pending", "message": "Checking temporary storage"}
        self.operation = {"state": "idle", "message": "No operation running"}
        self.update_task = None
        self.install_task = None
        self.account_task = None
        self.account_operation = {"state": "idle", "message": "Plex account setup has not started"}
        self.install_operation_path = self.state_dir / "plex-install-operation.json"
        if self.install_operation_path.exists():
            self.operation = read_json(self.install_operation_path)
            if self.operation.get("state") == "running":
                self.operation.update(
                    state="failed",
                    indeterminate=False,
                    message="Plex installation was interrupted; review the app runtime before retrying",
                )
                save_json(self.install_operation_path, self.operation)
        self.libraries_ready = False
        self.vpn = PlexVPN(self)
        self.shared_vpn = None

    async def uninstall_status(self, *, check_installing=True):
        installation_id, policy = self.removal_identity()
        if (
            check_installing
            and self.operation.get("action") == "install"
            and self.operation.get("state") == "running"
        ):
            return {
                "state": "running",
                "installationId": installation_id,
                "message": self.operation.get("message"),
            }
        path = self.state_dir / "plex-removal.json"
        record = read_json(path) if path.exists() else {}
        if record.get("installationId") == installation_id and record.get("configurationReset"):
            from urllib.parse import quote

            filters = quote(
                json.dumps(
                    {
                        "label": [
                            "org.mediahub.installation=" + installation_id,
                            "org.mediahub.package=org.mediahub.plex",
                        ]
                    }
                )
            )
            containers = await self.request("GET", "/containers/json?all=true&filters=" + filters)
            vpn = (
                await self.vpn._container(required=False) if policy and policy.vpnEnabled else None
            )
            relay = await self.shared_vpn.owned_relay("plex") if self.shared_vpn else None
            assigned = self.shared_vpn.state("plex").get("enabled") if self.shared_vpn else False
            if not containers and vpn is None and relay is None and not assigned:
                return {
                    "state": "succeeded",
                    "installationId": installation_id,
                    "dataPreserved": True,
                    "configurationReset": True,
                }
        operation = self.operation if self.operation.get("action") == "remove-runtime" else {}
        if operation.get("state") == "succeeded" and not record.get("configurationReset"):
            operation = {}  # Older receipts preserved settings; offer the new reset.
        return {
            "state": operation.get("state", "ready"),
            "installationId": installation_id,
            "message": operation.get("message"),
        }

    def removal_identity(self):
        # A failed first install may not have written the managed runtime policy.
        # Its durable, server-created operation still proves which install ran.
        policy_file = getattr(self.control, "policy_file", None)
        if policy_file is not None and not Path(policy_file).exists():
            operation = self.operation
            identity = operation.get("installationId", "")
            if (
                operation.get("action") in {"install", "remove-runtime"}
                and re.fullmatch(r"[a-z][a-z0-9-]{2,40}", identity)
                and operation.get("hostId") == self.policy().hostId
            ):
                return identity, None
        policy = self.control.policy()
        return policy.installationId, policy

    @storage_operation
    async def uninstall(self, installation_id):
        identity, policy = self.removal_identity()
        if installation_id != identity:
            raise DomainError(
                "confirmation_required", "Exact installation confirmation required", 409
            )
        if (
            self.operation.get("state") == "running"
            or self.control.lock.locked()
            or (self.install_task and not self.install_task.done())
            or (self.account_task and not self.account_task.done())
        ):
            raise DomainError("operation_busy", "Another Plex operation is running", 409)
        plan_path = self.state_dir / "plex-plan.json"
        if plan_path.exists():
            labels = read_json(plan_path).get("container", {}).get("Labels", {})
            if labels.get("org.mediahub.plex.gpu.revision"):
                raise DomainError(
                    "plex_extension_linked",
                    "Disconnect the GPU Transcoder extension before uninstalling Plex.",
                    409,
                )
        failed_install = (
            policy is None
            or self.operation.get("failedInstallation")
            or (
                self.operation.get("action") == "install"
                and self.operation.get("state") == "failed"
            )
        )
        receipt = self.state_dir / "plex-removal.json"
        failed_install = (
            failed_install
            or self.operation.get("action") == "remove-runtime"
            or (receipt.exists() and read_json(receipt).get("installationId") == identity)
        )
        self.operation = {
            "state": "running",
            "action": "remove-runtime",
            "installationId": identity,
            "hostId": self.operation.get("hostId"),
            "failedInstallation": bool(failed_install),
        }
        if failed_install:
            save_json(self.install_operation_path, self.operation)
            self.update_task = asyncio.create_task(self.remove_failed_install(identity, policy))
        else:
            self.update_task = asyncio.create_task(self.remove_runtime(policy))
        return {"state": "accepted", "dataPreserved": True}

    async def reset_configuration(self, identity):
        from agent.app_reset import reset_mounts

        approved = self.policy()
        plan_path = self.state_dir / "plex-reset-plan.json"
        if not plan_path.exists():
            plan_path = self.state_dir / "plex-plan.json"
        if not plan_path.exists() and (
            not self.control.policy_file or not Path(self.control.policy_file).exists()
        ):
            self.vault.delete(identity)
            self.vault.delete(identity + "-rollback")
            return
        if not plan_path.exists():
            retained = self.control.policy()
            candidates = {
                Path(choice.path) / identity
                for choice in approved.storage.values()
                if choice.kind == "appdata"
            }
            roots = [
                root
                for root in candidates
                if any(root in Path(m.source).parents and not m.readOnly for m in retained.mounts)
            ]
            if len(roots) > 1:
                raise DomainError(
                    "unsafe_storage", "Plex configuration ownership is ambiguous", 409
                )
            if not roots:
                self.vault.delete(identity)
                self.vault.delete(identity + "-rollback")
                return
            plan = {"installation": {"installationId": identity}, "appdataPath": str(roots[0])}
        else:
            plan = read_json(plan_path)
        if plan["installation"]["installationId"] != identity:
            raise DomainError("installation_changed", "Plex reset identity changed", 409)
        allowed = {
            Path(choice.path) / identity
            for choice in approved.storage.values()
            if choice.kind == "appdata"
        }
        roots = [Path(plan["appdataPath"])]
        if roots[0] not in allowed:
            raise DomainError("unsafe_storage", "Plex reset directory is not approved", 409)
        if not await self.control.storage_verified(approved):
            raise DomainError("storage_unverified", "Storage is not verified mounted", 409)
        # Each directory is installation-owned; parent storage and media are excluded.
        for root in roots:
            if not root.exists():
                continue
            if root.resolve() != root:
                raise DomainError("unsafe_storage", "Plex configuration path changed", 409)
            mounts = [{"Type": "bind", "Source": str(root), "Target": "/data", "ReadOnly": False}]
            for row in await self.request("GET", "/containers/json?all=1"):
                inspected = await self.request("GET", "/containers/" + row["Id"] + "/json")
                if any(
                    Path(m["Source"]) == root or root in Path(m["Source"]).parents
                    for m in inspected.get("Mounts", [])
                ):
                    raise DomainError(
                        "app_dependency", "Another container uses Plex configuration", 409
                    )
            await reset_mounts(
                self.request, approved.initImage, mounts, uid=approved.uid, gid=approved.gid
            )
        self.vault.delete(identity)
        self.vault.delete(identity + "-rollback")
        self.last_saved = None
        self.libraries_ready = False
        self.account_operation = {"state": "idle", "message": "Plex account setup has not started"}
        self.lan_checked_at = 0
        for name in (
            "plex-plan.json",
            "plex-update-recovery.json",
            "plex-shared-remote.json",
            "plex-lan.json",
            "plex-public-url.json",
            "plex-transcode-migration.json",
        ):
            (self.state_dir / name).unlink(missing_ok=True)

    async def remove_failed_install(self, installation_id, policy):
        try:
            async with self.control.lock:
                from urllib.parse import quote

                labels = {
                    "org.mediahub.installation": installation_id,
                    "org.mediahub.package": "org.mediahub.plex",
                }
                filters = quote(
                    json.dumps({"label": [key + "=" + value for key, value in labels.items()]})
                )
                listing = await self.request("GET", "/containers/json?all=true&filters=" + filters)
                owned = []
                name = "mediahub-" + installation_id
                for row in listing:
                    item = await self.request("GET", f"/containers/{row['Id']}/json")
                    actual = item.get("Config", {}).get("Labels", {}) or {}
                    if any(actual.get(key) != value for key, value in labels.items()) or item.get(
                        "Name"
                    ) not in {"/" + name, "/" + name + "-prepare"}:
                        raise DomainError(
                            "plex_ownership_mismatch",
                            "Plex runtime does not match host policy",
                            409,
                        )
                    if policy and item["Name"] == "/" + name:
                        verified = await self.control.inspect(policy)
                        if verified["Id"] != item["Id"]:
                            raise DomainError(
                                "plex_ownership_mismatch",
                                "Plex runtime does not match host policy",
                                409,
                            )
                    owned.append(item)
                if policy and any(
                    item["Name"] == "/" + name and item["State"].get("Running") for item in owned
                ):
                    await self.checkpoint(policy)
                if policy:
                    self.control.save_intent(policy, False)
                for item in owned:
                    if item["State"].get("Running"):
                        await self.request("POST", f"/containers/{item['Id']}/stop?t=30")
                    await self.request("DELETE", f"/containers/{item['Id']}?force=false&v=false")
                if await self.request("GET", "/containers/json?all=true&filters=" + filters):
                    raise DomainError(
                        "removal_unverified", "Runtime removal has not passed its final checks", 409
                    )
            if self.shared_vpn:
                await self.shared_vpn.cleanup_removed("plex")
            await self.reset_configuration(installation_id)
            save_json(
                self.state_dir / "plex-removal.json",
                {"installationId": installation_id, "configurationReset": True},
            )
            self.operation.update(
                state="succeeded", message="Plex runtime and settings removed; media preserved"
            )
        except DomainError as error:
            self.operation.update(state="failed", message=error.message)
        except Exception:
            self.operation.update(
                state="failed", message="Runtime removal stopped; persistent data was not deleted"
            )
        finally:
            save_json(self.install_operation_path, self.operation)

    async def remove_runtime(self, policy):
        try:
            async with self.control.lock:
                plex = await self.control.inspect(policy)
                vpn = await self.vpn._container() if policy.vpnEnabled else None
                if plex["State"].get("Running"):
                    await self.checkpoint(policy)
                self.control.save_intent(policy, False)
                for item in (plex, vpn):
                    if item is None:
                        continue
                    if item["State"].get("Running"):
                        await self.request("POST", f"/containers/{item['Id']}/stop?t=30")
                    await self.request("DELETE", f"/containers/{item['Id']}?force=false&v=false")
                self.control.record("runtime_removed")
            if self.shared_vpn:
                await self.shared_vpn.cleanup_removed("plex")
            await self.reset_configuration(policy.installationId)
            save_json(
                self.state_dir / "plex-removal.json",
                {"installationId": policy.installationId, "configurationReset": True},
            )
            self.operation.update(
                state="succeeded", message="Plex runtime and settings removed; media preserved"
            )
        except Exception:
            self.operation.update(
                state="failed", message="Runtime removal stopped; persistent data was not deleted"
            )

    def policy(self):
        try:
            return PlexInstallPolicy.model_validate(read_json(Path(self.policy_file)))
        except (OSError, ValueError, TypeError):
            raise DomainError(
                "plex_install_disabled", "Plex installation is not configured", 409
            ) from None

    async def request(self, method, path, *, body=None, payload=None, binary=False):
        from urllib.parse import parse_qs, urlsplit

        if (
            self.shared_vpn
            and method == "POST"
            and path.startswith("/containers/create")
            and body
            and body.get("Labels", {}).get("org.mediahub.package") == "org.mediahub.plex"
        ):
            expected = "mediahub-" + body["Labels"].get("org.mediahub.installation", "")
            if self.control.policy_file and Path(self.control.policy_file).exists():
                expected = self.control.policy().container
            # Preparation, backup and restore helpers share ownership labels,
            # but their entrypoints, mounts and isolated networking must survive.
            if parse_qs(urlsplit(path).query).get("name") == [expected]:
                body = await self.shared_vpn.prepare("plex", body)
        if method == "POST" and path.startswith("/containers/create") and body:
            from agent.resource_control import apply_saved_resources

            expected = (
                self.control.policy().container
                if self.control.policy_file and Path(self.control.policy_file).exists()
                else "mediahub-" + body.get("Labels", {}).get("org.mediahub.installation", "")
            )
            if parse_qs(urlsplit(path).query).get("name") == [expected]:
                body = apply_saved_resources(body, self.state_dir, "org.mediahub.plex")
        try:
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=str(self.control.socket)),
                base_url="http://docker",
                timeout=15 if method == "GET" else 60,
                trust_env=False,
            ) as client:
                response = await client.request(
                    method,
                    path,
                    json=body,
                    content=payload,
                    headers={"Content-Type": "application/x-tar"} if payload else None,
                )
                response.raise_for_status()
                if len(response.content) > 4 * 1024**2:
                    raise ValueError()
                return response.content if binary else response.json() if response.content else {}
        except httpx.HTTPStatusError as exc:
            if method == "GET" and path.startswith("/images/") and exc.response.status_code == 404:
                raise DomainError(
                    "plex_image_missing",
                    "Required Plex image is missing on the host; prepare the approved image and try again",
                    409,
                ) from None
            raise DomainError(
                "plex_provision_failed", "Plex runtime operation failed", 503
            ) from None
        except (httpx.HTTPError, ValueError):
            raise DomainError(
                "plex_provision_failed", "Plex runtime operation failed", 503
            ) from None

    async def options(self):
        policy = self.policy()
        return {
            "hostId": policy.hostId,
            "storage": [
                {"id": key, "label": item.label, "kind": item.kind}
                for key, item in {**policy.storage, **temp_choices(policy)}.items()
            ],
        }

    async def ensure_libraries(self, policy):
        if self.libraries_ready:
            return
        plan = read_json(self.state_dir / "plex-plan.json")
        if plan.get("bootstrapLibraries") is not True:
            # Old installs adopt Plex's live libraries; subsequent user edits win.
            self.libraries_ready = True
            return
        sections = await self.control.plex_get(policy, "/library/sections")
        existing = {
            tuple(sorted(loc.get("path", "") for loc in section.findall("Location")))
            for section in sections.findall("Directory")
        }
        defaults = {
            "movies": ("Movies", "movie", "Plex Movie", "tv.plex.agents.movie"),
            "tv": ("TV Shows", "show", "Plex TV Series", "tv.plex.agents.series"),
            "other": ("Other Media", "movie", "Plex Video Files", "tv.plex.agents.none"),
        }
        for kind, paths in plan["libraries"].items():
            if not paths or tuple(sorted(paths)) in existing:
                continue
            name, media_type, scanner, agent = defaults[kind]
            params = [
                ("name", name),
                ("type", media_type),
                ("scanner", scanner),
                ("agent", agent),
                ("language", "en-US"),
                *(("location", path) for path in paths),
            ]
            await self.control.plex_get(policy, "/library/sections", "POST", params=params)
        plan["bootstrapLibraries"] = False
        save_json(self.state_dir / "plex-plan.json", plan)
        self.libraries_ready = True
        self.control.record("libraries_ready")

    async def ensure_lan(self, policy):
        # Fresh installs and existing installations share the same migration.
        # Poll slowly once successful, while leaving failed publication retryable.
        if time.monotonic() - getattr(self, "lan_checked_at", 0) < 60:
            return
        from agent.plex_lan import configure

        await configure(self, policy)
        self.lan_checked_at = time.monotonic()

    async def plan(self, spec):
        policy = self.policy()
        plan = installation_plan(policy, spec)
        # The detailed mount plan stays inside the Agent. No runtime config or
        # account material is returned to the browser.
        return {
            "planDigest": plan["planDigest"],
            "installation": spec.model_dump(),
            "mediaReadOnly": True,
            "preferencesEncrypted": True,
            "port": 32400,
        }

    async def archive_write(self, name, files, uid, gid):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as archive:
            for path, content in files.items():
                entry = tarfile.TarInfo(path)
                entry.size, entry.mode, entry.uid, entry.gid = len(content), 0o600, uid, gid
                archive.addfile(entry, io.BytesIO(content))
        await self.request(
            "PUT", f"/containers/{name}/archive?path=/config", payload=stream.getvalue()
        )

    async def preferences(self, policy):
        inspected = await self.request("GET", f"/containers/{policy.container}/json")
        if not inspected.get("State", {}).get("Running"):
            raise DomainError(
                "plex_stopped", "Plex is stopped; encrypted preferences retained", 409
            )
        # Docker's archive endpoint remounts every bind, which is prohibited for
        # read-only media binds inside an unprivileged LXC. Read the RAM file in
        # the owned container instead. No secret appears in argv or Docker logs.
        execution = await self.request(
            "POST",
            f"/containers/{policy.container}/exec",
            body={
                "AttachStdout": True,
                "AttachStderr": False,
                "Cmd": ["/bin/cat", PMS_ROOT + "/Preferences.xml"],
            },
        )
        data = await self.request(
            "POST",
            "/exec/" + execution["Id"] + "/start",
            body={"Detach": False, "Tty": False},
            binary=True,
        )
        status = await self.request("GET", "/exec/" + execution["Id"] + "/json")
        try:
            if status.get("ExitCode") != 0:
                raise ValueError()
            chunks = []
            while data:
                if len(data) < 8 or data[0] != 1:
                    raise ValueError()
                size = int.from_bytes(data[4:8], "big")
                if size > len(data) - 8:
                    raise ValueError()
                chunks.append(data[8 : 8 + size])
                data = data[8 + size :]
            content = b"".join(chunks)
            if len(content) > 131072:
                raise ValueError()
            root = ET.fromstring(content)
            if root.tag != "Preferences":
                raise ValueError()
            return content
        except (ValueError, ET.ParseError, tarfile.TarError, OSError):
            raise DomainError(
                "plex_preferences_invalid", "Plex preferences are unavailable", 503
            ) from None

    async def checkpoint(self, policy):
        content = await self.preferences(policy)
        fingerprint = hashlib.sha256(content).digest()
        if fingerprint != self.last_saved:
            key = policy.installationId
            if self.vault.status(key)["configured"]:
                self.vault.replace(key, content)
            else:
                self.vault.put(key, content)
            self.last_saved = fingerprint

    async def helper(self, policy, plan, initialize=False):
        name = plan["name"] + "-prepare"
        labels = {
            key: value
            for key, value in plan["container"]["Labels"].items()
            if not key.startswith("org.mediahub.vpn.")
        }
        labels["org.mediahub.plex.role"] = "preparation"
        # Never overwrite an unrelated container with the same name.
        listing = await self.request("GET", "/containers/json?all=1")
        for row in listing:
            if "/" + name not in row.get("Names", []):
                continue
            previous = await self.request("GET", "/containers/" + row["Id"] + "/json")
            owned = previous.get("Config", {}).get("Labels", {})
            if (
                previous.get("Name") != "/" + name
                or previous.get("State", {}).get("Running") is not False
                or any(
                    owned.get(key) != labels.get(key)
                    for key in ("org.mediahub.package", "org.mediahub.installation")
                )
            ):
                raise DomainError(
                    "plex_prepare_exists", "Previous Plex preparation requires recovery", 409
                )
            await self.request("DELETE", "/containers/" + row["Id"] + "?force=false&v=false")
        code = (
            "import pathlib,os,time,json; "
            "assert pathlib.Path('/sys/fs/cgroup/memory.swap.max').read_text().strip()=='0', 'Swap must be disabled'; "
            "p=pathlib.Path('/config/Library/Application Support/Plex Media Server'); "
            "p.mkdir(parents=True,exist_ok=True); "
            f"os.chown('/config',{policy.uid},{policy.gid}); "
            f"os.chown(p,{policy.uid},{policy.gid}); "
        )
        mounts = [plan["container"]["HostConfig"]["Mounts"][0]]
        if initialize or plan.get("appdataPath"):
            appdata = policy.storage[plan["installation"]["appdataStorageId"]].path
            mounts.append(
                {"Type": "bind", "Source": appdata, "Target": "/appdata", "ReadOnly": False}
            )
            from agent.plex_install import PERSISTENT_DIRECTORIES

            # mkdir without exist_ok claims a new directory, preventing accidental
            # adoption/chown of existing application or media data.
            code += (
                # FUSE checks the caller's effective UID; namespace-root cannot
                # bypass permissions on the host-owned media pool in an LXC.
                f"os.setegid({policy.gid}); os.seteuid({policy.uid}); "
                f"r=pathlib.Path('/appdata')/{plan['installation']['installationId']!r}; "
            )
            if initialize:
                code += (
                    "assert not r.exists() or (r.is_dir() and not r.is_symlink() and not any(r.iterdir())); "
                    "r.mkdir(mode=0o755, exist_ok=True); "
                    "[(r/d).mkdir(mode=0o755) "
                    f"for d in {PERSISTENT_DIRECTORIES!r}]; "
                )
            # In an unprivileged LXC, Docker's namespace root cannot bypass
            # FUSE directory permissions. Only app-owned mount roots need
            # read/traverse access; never chmod files, secrets or media mounts.
            code += (
                f"dirs=[r,*[r/d for d in {PERSISTENT_DIRECTORIES!r}]]; "
                f"assert all(d.is_dir() and not d.is_symlink() and d.stat().st_uid=={policy.uid} for d in dirs); "
                "[d.chmod((d.stat().st_mode & 0o777)|0o005) for d in dirs]; "
                "os.seteuid(0); os.setegid(0); "
            )
        code += "pathlib.Path('/config/.prepared').touch(mode=0o600); time.sleep(180)"
        await self.request(
            "POST",
            "/containers/create?name=" + name,
            body={
                "Image": policy.initImage,
                "Labels": labels,
                "User": "0:0",
                "Entrypoint": ["python", "-c", code],
                "HostConfig": {
                    "Mounts": mounts,
                    "NetworkMode": "none",
                    "Memory": 128 * 1024**2,
                    "MemorySwap": 128 * 1024**2,
                    "PidsLimit": 32,
                    "Ulimits": [{"Name": "core", "Soft": 0, "Hard": 0}],
                    "LogConfig": {"Type": "none", "Config": {}},
                },
            },
        )
        try:
            await self.request("POST", f"/containers/{name}/start")
        except DomainError:
            await self.remove_helper(name)
            raise
        for _ in range(30):
            try:
                await self.request(
                    "GET", f"/containers/{name}/archive?path=/config/.prepared", binary=True
                )
                return name
            except DomainError:
                await asyncio.sleep(0.2)
        await self.remove_helper(name)
        raise DomainError(
            "plex_prepare_failed", "Plex configuration directory could not be prepared", 409
        )

    async def remove_helper(self, name):
        with contextlib.suppress(DomainError):
            await self.request("POST", f"/containers/{name}/stop?t=2")
        with contextlib.suppress(DomainError):
            await self.request("DELETE", f"/containers/{name}")

    async def can_reinstall(self, installation_id):
        # A retained policy protects ownership and is not proof of a live runtime.
        # Only a completed, matching removal receipt can authorize reuse.
        if not Path(self.control.policy_file).exists():
            return False
        policy = self.control.policy()
        if policy.installationId != installation_id:
            return False
        receipt = self.state_dir / "plex-removal.json"
        saved = read_json(receipt) if receipt.exists() else {}
        if saved.get("installationId") == installation_id:
            from urllib.parse import quote

            labels = [
                "org.mediahub.installation=" + installation_id,
                "org.mediahub.package=org.mediahub.plex",
            ]
            rows = await self.request(
                "GET", "/containers/json?all=true&filters=" + quote(json.dumps({"label": labels}))
            )
            for row in rows:
                name = "/mediahub-" + installation_id + "-prepare"
                if row.get("Names") != [name]:
                    return False
                actual = await self.request("GET", "/containers/" + row["Id"] + "/json")
                owned = actual.get("Config", {}).get("Labels", {})
                if (
                    actual.get("Name") != name
                    or actual.get("State", {}).get("Running") is not False
                    or owned.get("org.mediahub.package") != "org.mediahub.plex"
                    or owned.get("org.mediahub.installation") != installation_id
                ):
                    return False
                await self.request("DELETE", "/containers/" + row["Id"] + "?force=false&v=false")
            if policy.vpnEnabled and await self.vpn._container(required=False):
                return False
            if self.shared_vpn:
                if self.shared_vpn.state("plex").get(
                    "enabled"
                ) or await self.shared_vpn.owned_relay("plex"):
                    return False
            # Also clear an owned scaffold left by a failed first reinstall.
            await self.reset_configuration(installation_id)
            save_json(receipt, {"installationId": installation_id, "configurationReset": True})
        status = await self.uninstall_status(check_installing=False)
        return status.get("state") == "succeeded" and status.get("dataPreserved") is True

    async def queue_install(self, body: PlexInstallRequest):
        # A cold Plex image can take minutes. Accept before downloading so a
        # browser/proxy timeout cannot cancel provisioning halfway through.
        if (self.install_task and not self.install_task.done()) or self.control.lock.locked():
            raise DomainError("operation_busy", "Another Plex operation is running", 409)
        policy = self.policy()
        plan = installation_plan(policy, body.installation)
        if plan["planDigest"] != body.reviewedPlanDigest:
            raise DomainError(
                "plex_plan_changed", "Review the current installation plan first", 409
            )
        if Path(self.control.policy_file).exists() and not await self.can_reinstall(
            body.installation.installationId
        ):
            raise DomainError("plex_already_installed", "Managed Plex is already installed", 409)
        self.operation = {
            "state": "running",
            "action": "install",
            "hostId": policy.hostId,
            "installationId": body.installation.installationId,
            "phase": "preparing",
            "progress": 0,
            "indeterminate": True,
            "message": "Preparing installation",
        }
        save_json(self.install_operation_path, self.operation)
        self.install_task = asyncio.create_task(self._run_install(body))
        return {
            "state": "accepted",
            "installationId": body.installation.installationId,
            "message": self.operation["message"],
        }

    async def installation_status(self):
        # A corrected mount permission may allow a previously blocked start.
        # Accept recovery only for the exact owned, running runtime and storage.
        if (
            self.operation.get("action") == "install"
            and self.operation.get("state") == "failed"
            and self.operation.get("phase") == "start"
        ):
            with contextlib.suppress(DomainError, OSError, ValueError):
                policy = self.control.policy()
                if policy.installationId == self.operation.get("installationId"):
                    row = await self.control.inspect(policy)
                    if row["State"].get("Running") and await self.control.storage_verified(policy):
                        self.operation.update(
                            state="succeeded",
                            phase="complete",
                            progress=100,
                            message="Plex started; account and libraries are being checked",
                        )
                        save_json(self.install_operation_path, self.operation)
        return {"operation": self.operation}

    @storage_operation
    async def _run_install(self, body):
        try:
            await self.install(body)
            self.operation.update(
                state="succeeded",
                phase="complete",
                progress=100,
                message="Plex started; account and libraries are being checked",
            )
        except DomainError as error:
            self.operation.update(state="failed", message=error.message)
        except Exception:
            self.operation.update(
                state="failed",
                message="Plex installation failed; media and persistent data were retained",
            )
        finally:
            self.operation["indeterminate"] = False
            save_json(self.install_operation_path, self.operation)

    def install_progress(self, phase, progress, message, indeterminate=False):
        self.operation.update(
            phase=phase, progress=progress, message=message, indeterminate=indeterminate
        )
        save_json(self.install_operation_path, self.operation)

    async def close(self):
        if self.account_task and not self.account_task.done():
            self.account_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.account_task
        if self.install_task and not self.install_task.done():
            self.install_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.install_task

    async def install(self, body: PlexInstallRequest):
        async with self.control.lock:
            policy = self.policy()
            plan = installation_plan(policy, body.installation)
            if plan["planDigest"] != body.reviewedPlanDigest:
                raise DomainError(
                    "plex_plan_changed", "Review the current installation plan first", 409
                )
            reinstall = await self.can_reinstall(body.installation.installationId)
            if Path(self.control.policy_file).exists() and not reinstall:
                raise DomainError(
                    "plex_already_installed", "Managed Plex is already installed", 409
                )
            guard = PlexPolicy(
                hostId=policy.hostId,
                container=plan["name"],
                imageId="sha256:" + "0" * 64,
                installationId=body.installation.installationId,
                preferencesPath="",
                mounts=[],
                storageMarkers=policy.storageMarkers,
                hostMountSnapshot=policy.hostMountSnapshot,
                requiredMounts=policy.requiredMounts,
                requiredFilesystemUuids=policy.requiredFilesystemUuids,
            )
            if not await self.control.storage_verified(guard):
                raise DomainError(
                    "storage_unavailable",
                    "Media storage is not verified; installation blocked",
                    409,
                )
            save_json(self.state_dir / "plex-reset-plan.json", plan)
            self.install_progress("download", 10, "Downloading app image", indeterminate=True)
            image = await pull_latest(self.control.socket, "lscr.io/linuxserver/plex")
            plan["container"]["Image"] = publisher_reference(image, "lscr.io/linuxserver/plex")
            self.install_progress("storage", 50, "Checking storage and preparing container")
            existing = await self.request("GET", "/volumes")
            volume = next(
                (
                    v
                    for v in existing.get("Volumes") or []
                    if v["Name"] == plan["runtimeVolume"]["Name"]
                ),
                None,
            )
            if volume is not None:
                expected = plan["runtimeVolume"]
                if (
                    not reinstall
                    or any(volume.get(key) != expected[key] for key in ("Labels", "Driver"))
                    or volume.get("Options") != expected["DriverOpts"]
                ):
                    raise DomainError(
                        "plex_volume_exists", "Existing runtime volume requires recovery", 409
                    )
            else:
                await self.request("POST", "/volumes/create", body=plan["runtimeVolume"])
            helper = await self.helper(policy, plan, initialize=True)
            try:
                root = ET.Element(
                    "Preferences",
                    FriendlyName=body.installation.serverName,
                    PublishServerOnPlexOnlineKey="0",
                    ManualPortMappingMode="1",
                    TranscoderTempDirectory="/transcode",
                    TranscoderPersistSessionDirs="0",
                )
                content = ET.tostring(root, encoding="utf-8", xml_declaration=True)
                if policy.reuseEncryptedPreferences and not reinstall:
                    content = self.vault.get(body.installation.installationId)
                    if ET.fromstring(content).tag != "Preferences":
                        raise DomainError(
                            "plex_identity_invalid", "Encrypted Plex identity is invalid", 409
                        )
                    from agent.plex_transcode import preferences

                    content = preferences(content, True)
                    self.vault.replace(body.installation.installationId, content)
                else:
                    reference = body.installation.installationId
                    if self.vault.status(reference)["configured"]:
                        self.vault.replace(reference, content)
                    else:
                        self.vault.put(reference, content)
                files = {
                    "Library/Application Support/Plex Media Server/Preferences.xml": content,
                    ".claim": body.claimToken.get_secret_value().encode()
                    if body.claimToken
                    else b"",
                }
                await self.archive_write(helper, files, policy.uid, policy.gid)
                from agent.plex_transcode import prepare

                await prepare(self, plan)
                self.install_progress("container", 80, "Creating app container")
                await self.request(
                    "POST", "/containers/create?name=" + plan["name"], body=plan["container"]
                )
                guard.imageId = image["Id"]
                guard.apiUrl = f"http://{policy.bindAddress}:32400"
                guard.apiNetwork = policy.controlNetwork
                guard.controlStatePath = str(self.state_dir / "plex-intent.json")
                # Docker resolves named volumes to a host mountpoint. Capture the
                # exact actual mount set once, then enforce it for every action.
                inspected = await self.request("GET", f"/containers/{plan['name']}/json")
                guard.mounts = [
                    PlexMount(source=m["Source"], target=m["Destination"], readOnly=not m["RW"])
                    for m in inspected["Mounts"]
                ]
                plan["bootstrapLibraries"] = True
                save_json(self.state_dir / "plex-plan.json", plan)
                save_json(Path(self.control.policy_file), guard.model_dump())
                (self.state_dir / "plex-removal.json").unlink(missing_ok=True)
                self.control.save_intent(guard, True)
                self.install_progress("start", 90, "Starting app container")
                await self.request("POST", f"/containers/{plan['name']}/start")
                self.control.record("installed")
                return {
                    "state": "accepted",
                    "installationId": guard.installationId,
                    "message": "Plex started; account claim and library readiness are being checked",
                }
            finally:
                await self.remove_helper(helper)

    async def start(self, policy):
        """Restore encrypted preferences before the only container start path."""
        self.control.diagnose("runtime.start_requested", container=policy.container)
        if self.shared_vpn and not await self.shared_vpn.ready(
            "plex", await self.control.inspect(policy)
        ):
            raise DomainError(
                "vpn_relay_unverified", "VPN relay is unavailable; Plex start blocked", 409
            )
        if not await self.control.storage_verified(policy):
            raise DomainError(
                "storage_unavailable", "Media storage is unavailable; Plex start blocked", 409
            )
        plan = read_json(self.state_dir / "plex-plan.json")
        install_policy = self.policy()
        from agent.plex_transcode import preferences, prepare

        has_temp = any(
            m.get("Target") == "/transcode" for m in plan["container"]["HostConfig"]["Mounts"]
        )
        if has_temp:
            await prepare(self, plan, clean=True)
        vpn_port = await self.vpn.prepare(policy) if policy.vpnEnabled else None
        helper = await self.helper(install_policy, plan)
        started = False
        try:
            content = preferences(self.vault.get(policy.installationId), has_temp)
            await self.archive_write(
                helper,
                {
                    "Library/Application Support/Plex Media Server/Preferences.xml": content,
                    ".claim": b"",
                },
                install_policy.uid,
                install_policy.gid,
            )
            from agent.plex_gpu_start import activate_relay, prepare_vendor

            await prepare_vendor(self, policy, plan)
            await self.request("POST", f"/containers/{policy.container}/start")
            started = True
            if policy.vpnEnabled:
                await self.vpn.activate(policy, vpn_port)
            await activate_relay(self, policy, plan)
        except Exception as error:
            if policy.vpnEnabled:
                self.vpn.current["lastErrorCode"] = (
                    error.code
                    if isinstance(error, DomainError)
                    else "plex_start_" + type(error).__name__.lower()
                )
            if started:
                with contextlib.suppress(DomainError):
                    await self.request("POST", f"/containers/{policy.container}/stop?t=10")
            if policy.vpnEnabled:
                await self.vpn.stop()
            raise
        finally:
            await self.remove_helper(helper)

    async def stop(self, policy):
        self.control.diagnose("runtime.stop_requested", container=policy.container)
        # Keep the RAM volume alive through Plex's final preference flush. A
        # checkpoint failure must NEVER prevent stopping an unsafe container.
        helper = None
        with contextlib.suppress(DomainError, OSError, ValueError):
            await self.checkpoint(policy)
            helper = await self.helper(self.policy(), read_json(self.state_dir / "plex-plan.json"))
        try:
            await self.request("POST", f"/containers/{policy.container}/stop?t=30")
            if helper:
                from types import SimpleNamespace

                with contextlib.suppress(DomainError, OSError, ValueError):
                    content = await self.preferences(SimpleNamespace(container=helper))
                    self.vault.replace(policy.installationId, content)
                    self.last_saved = hashlib.sha256(content).digest()
        finally:
            if helper:
                await self.remove_helper(helper)
            if policy.vpnEnabled:
                await self.vpn.stop()

    async def enable_vpn(self, profile: bytes):
        """One-time, rollback-safe conversion of an existing Plex runtime."""

        async with self.control.lock:
            policy = self.control.policy()
            install_policy = self.policy()
            if install_policy.vpn is None:
                raise DomainError(
                    "plex_vpn_policy_missing", "Plex VPN is not approved on this host", 409
                )
            if policy.vpnEnabled:
                raise DomainError("plex_vpn_already_enabled", "Plex VPN is already enabled", 409)
            before = await self.control.inspect(policy)
            plan = read_json(self.state_dir / "plex-plan.json")
            old_policy = policy.model_copy(deep=True)
            old_plan = json.loads(json.dumps(plan))
            desired = self.control.intent(policy)
            backup_name = policy.container + "-pre-vpn"
            rows = await self.request("GET", "/containers/json?all=1")
            if any("/" + backup_name in row.get("Names", []) for row in rows):
                raise DomainError(
                    "plex_vpn_migration_conflict", "A previous Plex VPN migration needs review", 409
                )
            self.vpn.store_profile(profile)
            self.operation = {"state": "running", "message": "Saving Plex configuration"}
            if before["State"].get("Running"):
                await self.checkpoint(policy)
                await self.stop(policy)
            self.control.save_intent(policy, False)
            renamed = False
            created = False
            try:
                await self.request(
                    "POST", f"/containers/{policy.container}/rename?name={backup_name}"
                )
                renamed = True
                plan["container"]["HostConfig"]["NetworkMode"] = (
                    "container:" + install_policy.vpn.container
                )
                plan["container"]["HostConfig"].pop("PortBindings", None)
                plan["container"].pop("ExposedPorts", None)
                plan["container"].pop("NetworkingConfig", None)
                plan["vpn"] = {
                    "provider": install_policy.vpn.provider,
                    "container": install_policy.vpn.container,
                    "expectedCountryCode": install_policy.vpn.expectedCountryCode,
                }
                plan["planDigest"] = hashlib.sha256(
                    json.dumps(
                        {key: value for key, value in plan.items() if key != "planDigest"},
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest()
                policy.vpnEnabled = True
                policy.apiNetwork = install_policy.controlNetwork
                save_json(self.state_dir / "plex-plan.json", plan)
                save_json(Path(self.control.policy_file), policy.model_dump())
                self.operation = {"state": "running", "message": "Verifying the Danish VPN"}
                await self.vpn.prepare(policy)
                await self.request(
                    "POST", "/containers/create?name=" + policy.container, body=plan["container"]
                )
                created = True
                self.operation = {
                    "state": "running",
                    "message": "Starting Plex through the verified VPN",
                }
                await self.start(policy)
                await self.control.plex_get(policy, "/identity")
                await self.checkpoint(policy)
                await self.request("DELETE", f"/containers/{backup_name}?v=false")
                renamed = False
                self.control.save_intent(policy, desired)
                if not desired:
                    await self.stop(policy)
                self.operation = {
                    "state": "succeeded",
                    "message": "Plex remote access is protected by the Danish VPN",
                }
                self.control.record("vpn_enabled")
                return {
                    "state": "succeeded",
                    "message": "Plex VPN enabled and verified",
                }
            except Exception:
                self.operation = {
                    "state": "failed",
                    "message": "Plex VPN activation failed; the original Plex runtime was restored",
                }
                if created:
                    with contextlib.suppress(DomainError):
                        current = await self.request("GET", f"/containers/{policy.container}/json")
                        if current["State"].get("Running"):
                            await self.request("POST", f"/containers/{policy.container}/stop?t=10")
                        await self.request("DELETE", f"/containers/{policy.container}?v=false")
                await self.vpn.stop()
                save_json(self.state_dir / "plex-plan.json", old_plan)
                save_json(Path(self.control.policy_file), old_policy.model_dump())
                if renamed:
                    await self.request(
                        "POST", f"/containers/{backup_name}/rename?name={old_policy.container}"
                    )
                self.control.save_intent(old_policy, desired)
                if desired:
                    await self.start(old_policy)
                self.control.record("vpn_enable_failed")
                raise

    async def update_check(self):
        """Read publisher metadata only; PMS's updater is not the image updater."""
        policy = self.control.policy()
        async with self.control.lock:
            container = await self.control.inspect(policy)
            installed = container.get("Config", {}).get("Image", "")
            repository = "lscr.io/linuxserver/plex"
            prefix = repository + "@"
            result = {
                "supported": False,
                "updateAvailable": False,
                "updateSource": "container-image",
                "checkRequested": True,
                "downloadRequested": False,
                "installationRequested": False,
                "checkedAt": time.time(),
                "checkStatus": "checked",
                "installedVersion": None,
                "latestVersion": None,
            }
            pinned_reference = (
                isinstance(installed, str)
                and installed.startswith(prefix)
                and re.fullmatch(r"sha256:[a-f0-9]{64}", installed[len(prefix) :])
            )
            # Host storage edits preserve the immutable image ID in Docker's
            # create request. Recover publisher identity from that exact image,
            # never from an arbitrary tag or another container's metadata.
            owned_image_id = installed == policy.imageId and bool(
                re.fullmatch(r"sha256:[a-f0-9]{64}", installed or "")
            )
            if not pinned_reference and not owned_image_id:
                return {
                    **result,
                    "reason": "Installed Plex image is not pinned to the managed LinuxServer publisher",
                }
            local = await self.request("GET", f"/images/{policy.imageId}/json")
            if not pinned_reference:
                candidates = [
                    reference
                    for reference in local.get("RepoDigests", [])
                    if isinstance(reference, str)
                    and reference.startswith(prefix)
                    and re.fullmatch(r"sha256:[a-f0-9]{64}", reference[len(prefix) :])
                ]
                if local.get("Id") != policy.imageId or len(candidates) != 1:
                    return {
                        **result,
                        "reason": "Installed Plex publisher digest could not be verified",
                    }
                installed = candidates[0]
            if installed not in local.get("RepoDigests", []):
                return {
                    **result,
                    "reason": "Installed Plex publisher digest could not be verified",
                }
            remote = await self.request("GET", f"/distribution/{repository}:latest/json")
            digest = remote.get("Descriptor", {}).get("digest", "")
            if not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
                raise DomainError(
                    "plex_update_check_invalid", "Plex publisher image digest is unavailable", 503
                )
            platforms = remote.get("Platforms") or []
            if not any(
                platform.get("os") == local.get("Os")
                and platform.get("architecture") == local.get("Architecture")
                and platform.get("variant", "") == local.get("Variant", "")
                for platform in platforms
                if isinstance(platform, dict)
            ):
                return {
                    **result,
                    "reason": "Plex publisher image compatibility could not be verified",
                }
            available = digest != installed[len(prefix) :]
            if available:
                pinned = await self.request("GET", f"/distribution/{installed}/json")
                media_type = remote.get("Descriptor", {}).get("mediaType")
                if (
                    media_type
                    not in (
                        "application/vnd.oci.image.index.v1+json",
                        "application/vnd.docker.distribution.manifest.list.v2+json",
                        "application/vnd.oci.image.manifest.v1+json",
                        "application/vnd.docker.distribution.manifest.v2+json",
                    )
                    or pinned.get("Descriptor", {}).get("mediaType") != media_type
                    or pinned.get("Descriptor", {}).get("digest") != installed[len(prefix) :]
                ):
                    return {
                        **result,
                        "reason": "Installed and latest Plex publisher manifest types cannot be compared",
                    }
            return {
                **result,
                "supported": True,
                "updateAvailable": available,
                "installedVersion": installed[len(prefix) :],
                "latestVersion": digest,
                "installedPlexVersion": package_version(local.get("Config") or {}),
                "imagePlatform": {
                    "os": local.get("Os"),
                    "architecture": local.get("Architecture"),
                    "variant": local.get("Variant", ""),
                },
                "message": (
                    "A new publisher image is available; the Plex server version may be unchanged."
                    if available
                    else "Plex managed image is already up to date."
                ),
            }

    async def update(self, expected_digest=None):
        if (self.update_task and not self.update_task.done()) or (
            self.account_task and not self.account_task.done()
        ):
            raise DomainError("plex_busy", "Another Plex operation is running", 409)
        # Validate ownership before admitting a background operation.
        await self.control.inspect(self.control.policy())
        # Ownership inspection yields; another request may have admitted an update.
        if (self.update_task and not self.update_task.done()) or (
            self.account_task and not self.account_task.done()
        ):
            raise DomainError("plex_busy", "Another Plex operation is running", 409)
        self.expected_digest = expected_digest
        self.operation = {
            "state": "running",
            "message": "Checking the image publisher",
            "operationId": uuid4().hex,
        }
        self.update_task = asyncio.create_task(self._update())
        return self.operation

    async def pull_image(self):
        # Fixed trusted repository; no user-controlled registry, tag or command.
        try:
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=str(self.control.socket)),
                base_url="http://docker",
                timeout=httpx.Timeout(600, connect=5),
                trust_env=False,
            ) as client:
                async with client.stream(
                    "POST",
                    "/images/create",
                    params={
                        "fromImage": "lscr.io/linuxserver/plex",
                        "tag": "latest",
                    },
                ) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if len(line) > 65536 or (line and json.loads(line).get("error")):
                            raise ValueError()
            return await self.request("GET", "/images/lscr.io/linuxserver/plex:latest/json")
        except (httpx.HTTPError, ValueError):
            raise DomainError(
                "plex_update_download_failed", "Plex image could not be downloaded", 503
            ) from None

    async def snapshot_appdata(self, policy, plan):
        """Offline DB/config snapshot. Media and large rebuildable caches excluded."""
        import uuid

        name = plan["name"] + "-backup-" + uuid.uuid4().hex[:8]
        stamp = "before-update-" + uuid.uuid4().hex
        root = Path(plan["appdataPath"])
        code = (
            "import pathlib,shutil,os; r=pathlib.Path('/appdata'); "
            f"source=r/{root.name!r}; target=r/{stamp!r}; "
            "assert source.is_dir() and not source.is_symlink(); "
            "names=['Media','Metadata','Plug-ins','Plug-in Support','Scanners']; "
            "size=sum(p.stat().st_size for n in names for p in (source/n).rglob('*') if p.is_file()); "
            "assert shutil.disk_usage(r).free>size+1024**3, 'Insufficient rollback space'; "
            "assert not any(p.is_symlink() for n in names for p in (source/n).rglob('*')), 'Unsafe app-data link'; "
            "target.mkdir(mode=0o700); "
            "[shutil.copytree(source/n,target/n) for n in names]; "
            "os.sync()"
        )
        await self.request(
            "POST",
            "/containers/create?name=" + name,
            body={
                "Image": self.policy().initImage,
                "User": f"{self.policy().uid}:{self.policy().gid}",
                "Labels": plan["container"]["Labels"],
                "Entrypoint": ["python", "-c", code],
                "Healthcheck": {"Test": ["NONE"]},
                "HostConfig": {
                    "NetworkMode": "none",
                    "Mounts": [
                        {
                            "Type": "bind",
                            "Source": str(root.parent),
                            "Target": "/appdata",
                            "ReadOnly": False,
                        }
                    ],
                    "Memory": 512 * 1024**2,
                    "MemorySwap": 512 * 1024**2,
                    "LogConfig": {"Type": "none", "Config": {}},
                    "Ulimits": [{"Name": "core", "Soft": 0, "Hard": 0}],
                },
            },
        )
        try:
            await self.request("POST", f"/containers/{name}/start")
            for _ in range(3600):
                state = (await self.request("GET", f"/containers/{name}/json"))["State"]
                if not state["Running"]:
                    if state["ExitCode"] != 0:
                        raise DomainError(
                            "plex_backup_failed",
                            "Plex rollback snapshot failed; update cancelled",
                            409,
                        )
                    return str(root.parent / stamp)
                await asyncio.sleep(1)
            raise DomainError("plex_backup_timeout", "Plex backup timed out; update cancelled", 503)
        finally:
            await self.remove_helper(name)

    @storage_operation
    async def _update(self):
        async with self.control.lock:
            identity = {k: self.operation[k] for k in ("operationId",) if k in self.operation}
            stopped = False
            quiesced = False
            try:
                policy = self.control.policy()
                before = await self.control.inspect(policy)
                if not await self.control.storage_verified(policy):
                    raise DomainError(
                        "storage_unavailable", "Media disk is unavailable; update blocked", 409
                    )
                image = await self.pull_image()
                if image["Id"] == policy.imageId:
                    self.operation = {
                        **identity,
                        "state": "succeeded",
                        "message": "Plex is already up to date",
                    }
                    return
                digest = next(
                    d
                    for d in image.get("RepoDigests", [])
                    if d.startswith("lscr.io/linuxserver/plex@sha256:")
                )
                expected = getattr(self, "expected_digest", None)
                if expected and digest != "lscr.io/linuxserver/plex@" + expected:
                    self.operation = {
                        **identity,
                        "state": "failed",
                        "message": "The selected release changed while waiting. Review it again",
                    }
                    return
                # A film may have started during the publisher transfer.
                # Yield before changing intent or taking a snapshot. Core owns
                # the durable wait and can retry the same approval later.
                if before["State"]["Running"]:
                    sessions = await self.control.plex_get(policy, "/status/sessions")
                    count = int(sessions.get("size", "-1"))
                    if count < 0:
                        raise ValueError("Playback count unavailable")
                    if count:
                        self.operation = {
                            **identity,
                            "state": "deferred",
                            "reason": "active_playback",
                            "activeStreams": count,
                            "message": "Plex is waiting for playback to finish",
                        }
                        return
                plan = read_json(self.state_dir / "plex-plan.json")
                self.operation = {
                    **identity,
                    "state": "running",
                    "message": "Saving Plex configuration for rollback",
                }
                desired = self.control.intent(policy)
                self.control.save_intent(policy, False)
                quiesced = True
                if before["State"]["Running"]:
                    await self.stop(policy)
                    stopped = True
                backup = await self.snapshot_appdata(policy, plan)
                checkpoint = self.vault.get(policy.installationId)
                rollback_reference = policy.installationId + "-rollback"
                if self.vault.status(rollback_reference)["configured"]:
                    self.vault.replace(rollback_reference, checkpoint)
                else:
                    self.vault.put(rollback_reference, checkpoint)
                # Keep the old stopped container. The new image is tested before
                # deleting anything, and persistent media is never a delete target.
                old_name = policy.container + "-rollback"
                listing = await self.request("GET", "/containers/json?all=1")
                if any("/" + old_name in row.get("Names", []) for row in listing):
                    previous = read_json(self.state_dir / "plex-update-recovery.json")
                    old = await self.request("GET", f"/containers/{old_name}/json")
                    if (
                        old["State"]["Running"]
                        or old["Image"] != previous["oldImage"]
                        or any(
                            old["Config"].get("Labels", {}).get(k) != v
                            for k, v in plan["container"]["Labels"].items()
                            if k != "org.mediahub.plex.gpu.revision"
                        )
                    ):
                        raise DomainError(
                            "plex_rollback_conflict",
                            "Existing rollback runtime requires inspection",
                            409,
                        )
                    await self.request("DELETE", f"/containers/{old_name}")
                await self.request("POST", f"/containers/{policy.container}/rename?name={old_name}")
                new_plan = json.loads(json.dumps(plan))
                new_plan["container"]["Image"] = digest
                save_json(
                    self.state_dir / "plex-update-recovery.json",
                    {
                        "oldContainer": old_name,
                        "oldImage": policy.imageId,
                        "appdataSnapshot": backup,
                        "oldPlan": plan,
                        "desiredRunning": desired,
                    },
                )
                self.control.save_intent(policy, False)
                self.operation = {
                    **identity,
                    "state": "running",
                    "message": "Starting the new Plex version",
                }
                await self.request(
                    "POST",
                    "/containers/create?name=" + policy.container,
                    body=new_plan["container"],
                )
                policy.imageId = image["Id"]
                save_json(Path(self.control.policy_file), policy.model_dump())
                save_json(self.state_dir / "plex-plan.json", new_plan)
                await self.start(policy)
                for _ in range(45):
                    try:
                        await self.control.plex_get(policy, "/identity")
                        break
                    except DomainError:
                        await asyncio.sleep(1)
                else:
                    raise DomainError(
                        "plex_update_not_ready",
                        "New Plex version did not become ready; rollback is available",
                        503,
                    )
                self.control.save_intent(policy, desired)
                if not desired:
                    await self.checkpoint(policy)
                    await self.request("POST", f"/containers/{policy.container}/stop?t=30")
                self.control.record("updated")
                self.operation = {
                    **identity,
                    "state": "succeeded",
                    "message": "Plex updated; configuration rollback snapshot retained",
                }
            except (DomainError, OSError, ValueError, KeyError, StopIteration):
                # Do not repeatedly start a partially migrated database. A failed
                # update stays stopped pending the controlled rollback action.
                if quiesced:
                    with contextlib.suppress(DomainError, OSError, ValueError):
                        policy = self.control.policy()
                        self.control.save_intent(policy, False)
                        if stopped:
                            await self.request("POST", f"/containers/{policy.container}/stop?t=30")
                self.operation = {
                    **identity,
                    "state": "failed",
                    "message": "Plex update failed. Media preserved; inspect rollback status before restarting.",
                }
                self.control.record("update_failed")

    @storage_operation
    async def rollback(self):
        async with self.control.lock:
            policy = self.control.policy()
            recovery = read_json(self.state_dir / "plex-update-recovery.json")
            plan = recovery["oldPlan"]
            root = Path(plan["appdataPath"])
            backup = Path(recovery["appdataSnapshot"])
            if (
                backup.parent != root.parent
                or not backup.name.startswith("before-update-")
                or plan["name"] != policy.container
            ):
                raise DomainError("plex_rollback_invalid", "Rollback metadata is invalid", 409)
            if not await self.control.storage_verified(policy):
                raise DomainError(
                    "storage_unavailable", "Media disk is unavailable; rollback blocked", 409
                )
            old = await self.request("GET", f"/containers/{recovery['oldContainer']}/json")
            if (
                old["Image"] != recovery["oldImage"]
                or old["Config"]["Labels"] != plan["container"]["Labels"]
            ):
                # Image labels may include vendor labels, compare ours below.
                labels = old["Config"].get("Labels", {})
                if old["Image"] != recovery["oldImage"] or any(
                    labels.get(k) != v for k, v in plan["container"]["Labels"].items()
                ):
                    raise DomainError(
                        "plex_rollback_ownership", "Rollback container ownership mismatch", 409
                    )
            self.control.save_intent(policy, False)
            listing = await self.request("GET", "/containers/json?all=1")
            if any("/" + policy.container in row.get("Names", []) for row in listing):
                await self.control.inspect(policy)
                await self.request("POST", f"/containers/{policy.container}/stop?t=30")
                await self.request("DELETE", f"/containers/{policy.container}")
            import uuid

            name = policy.container + "-restore-" + uuid.uuid4().hex[:8]
            failed = "failed-update-" + uuid.uuid4().hex
            code = (
                "import pathlib,shutil,os; r=pathlib.Path('/appdata'); "
                f"source=r/{backup.name!r}; target=r/{root.name!r}; saved=r/{failed!r}; "
                "assert source.is_dir() and not source.is_symlink() and target.is_dir() and not target.is_symlink(); "
                "names=['Media','Metadata','Plug-ins','Plug-in Support','Scanners']; "
                "assert all((source/n).is_dir() and not (source/n).is_symlink() and not (target/n).is_symlink() for n in names); "
                "size=sum(p.stat().st_size for n in names for p in (source/n).rglob('*') if p.is_file()); "
                "assert shutil.disk_usage(r).free>size+1024**3; saved.mkdir(mode=0o700); "
                "[( (target/n).rename(saved/n), shutil.copytree(source/n,target/n)) for n in names]; "
                f"[(os.chown(p,{self.policy().uid},{self.policy().gid})) for n in names for p in [target/n,*(target/n).rglob('*')]]; os.sync()"
            )
            await self.request(
                "POST",
                "/containers/create?name=" + name,
                body={
                    "Image": self.policy().initImage,
                    "User": "0:0",
                    "Labels": plan["container"]["Labels"],
                    "Entrypoint": ["python", "-c", code],
                    "HostConfig": {
                        "NetworkMode": "none",
                        "Mounts": [
                            {
                                "Type": "bind",
                                "Source": str(root.parent),
                                "Target": "/appdata",
                                "ReadOnly": False,
                            }
                        ],
                        "Memory": 128 * 1024**2,
                        "MemorySwap": 128 * 1024**2,
                        "Ulimits": [{"Name": "core", "Soft": 0, "Hard": 0}],
                        "LogConfig": {"Type": "none", "Config": {}},
                    },
                },
            )
            try:
                await self.request("POST", f"/containers/{name}/start")
                for _ in range(600):
                    state = (await self.request("GET", f"/containers/{name}/json"))["State"]
                    if not state["Running"]:
                        if state["ExitCode"] != 0:
                            raise DomainError(
                                "plex_restore_failed",
                                "Rollback could not finish; all app data retained",
                                409,
                            )
                        break
                    await asyncio.sleep(1)
                else:
                    raise DomainError(
                        "plex_restore_timeout", "Rollback timed out; Plex remains stopped", 503
                    )
            finally:
                await self.remove_helper(name)
            await self.request(
                "POST", f"/containers/{recovery['oldContainer']}/rename?name={policy.container}"
            )
            policy.imageId = recovery["oldImage"]
            self.vault.replace(
                policy.installationId, self.vault.get(policy.installationId + "-rollback")
            )
            self.last_saved = None
            save_json(Path(self.control.policy_file), policy.model_dump())
            save_json(self.state_dir / "plex-plan.json", plan)
            if recovery["desiredRunning"]:
                await self.start(policy)
            self.control.save_intent(policy, recovery["desiredRunning"])
            self.operation = {
                "state": "succeeded",
                "message": "Previous Plex version and database restored; media unchanged",
            }
            self.control.record("rolled_back")
            return self.operation
