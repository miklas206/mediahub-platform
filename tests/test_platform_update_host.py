import hashlib
import io
import json
import os
import stat
import sys
import tarfile
from types import SimpleNamespace

import pytest

import scripts.platform_update_host as host_module
from scripts.platform_update_host import HostUpdater, version_key

OPERATION = "a" * 32
CORE_REPOSITORY = "ghcr.io/example/mediahub-core"
AGENT_REPOSITORY = "ghcr.io/example/mediahub-agent"


def test_maintenance_staging_preserves_media_unknown_recent_and_nested_files(tmp_path, monkeypatch):
    updater = HostUpdater(tmp_path)
    staging = updater.updates / "staging"
    old = staging / OPERATION
    old.mkdir(parents=True)
    disposable = old / "mediahub-source.tar.gz"
    disposable.write_bytes(b"old source")
    media = old / "movie.mkv"
    media.write_bytes(b"media")
    nested = old / "downloads"
    nested.mkdir()
    (nested / "mediahub-source.tar.gz").write_bytes(b"keep")
    recent = staging / ("b" * 32)
    recent.mkdir()
    (recent / "mediahub-source.tar.gz").write_bytes(b"new source")
    for path in (old, disposable, media):
        os.utime(path, (1, 1))
    monkeypatch.setattr(updater, "_directory", lambda path, **kwargs: path)
    assert updater._cleanup_staging() == 1
    assert media.read_bytes() == b"media"
    assert (nested / "mediahub-source.tar.gz").read_bytes() == b"keep"
    assert (recent / "mediahub-source.tar.gz").exists()


def test_maintenance_limits_docker_cleanup_and_reports_failure(tmp_path, monkeypatch):
    commands = []
    updater = HostUpdater(tmp_path, runner=lambda args, **kwargs: commands.append(args) or "")
    updater.updates.mkdir()
    request = {
        "action": "maintenance",
        "operationId": OPERATION,
        "revision": "e" * 64,
        "checkedAt": int(host_module.time.time()),
    }
    monkeypatch.setattr(
        updater,
        "_maintenance_plan",
        lambda at: ({"revision": "e" * 64, "images": []}, set(), set()),
    )
    (updater.updates / "request.json").write_text(json.dumps(request))
    monkeypatch.setattr(
        updater, "_atomic_json", lambda path, value, **kwargs: path.write_text(json.dumps(value))
    )
    monkeypatch.setattr(updater, "_cleanup_package_cache", lambda **kwargs: 0)
    monkeypatch.setattr(updater, "_cleanup_staging", lambda **kwargs: 3)
    monkeypatch.setattr(updater, "_cleanup_update_images", lambda: None)
    updater._maintenance(request)
    assert commands == []
    status = json.loads((updater.updates / "maintenance-status.json").read_text())
    assert status["state"] == "succeeded"
    assert not (updater.updates / "request.json").exists()
    (updater.updates / "request.json").write_text(json.dumps(request))
    monkeypatch.setattr(
        updater, "_cleanup_staging", lambda **kwargs: (_ for _ in ()).throw(ValueError("private"))
    )
    updater._maintenance(request)
    status = json.loads((updater.updates / "maintenance-status.json").read_text())
    assert status["state"] == "failed"
    assert "private" not in status["message"]


def test_cleanup_has_no_blanket_docker_prune_commands():
    import inspect

    for method in (HostUpdater._maintenance, HostUpdater._cleanup_after_success):
        assert '"prune"' not in inspect.getsource(method)


@pytest.mark.parametrize("delta", [0, 2048, 2 * 1024**3, -4096])
def test_maintenance_reports_measured_space_and_signed_change(tmp_path, monkeypatch, delta):
    from types import SimpleNamespace

    updater = HostUpdater(tmp_path)
    updater.updates.mkdir()
    request = {
        "action": "maintenance",
        "operationId": OPERATION,
        "revision": "e" * 64,
        "checkedAt": int(host_module.time.time()),
    }
    monkeypatch.setattr(
        updater,
        "_maintenance_plan",
        lambda at: ({"revision": "e" * 64, "images": []}, set(), set()),
    )
    (updater.updates / "request.json").write_text(json.dumps(request))
    before = 10 * 1024**3
    free = [before]
    monkeypatch.setattr(
        "scripts.platform_update_host.shutil.disk_usage", lambda _: SimpleNamespace(free=free[0])
    )
    monkeypatch.setattr(
        updater, "_atomic_json", lambda path, value, **kwargs: path.write_text(json.dumps(value))
    )

    def clean(**kwargs):
        free[0] += delta
        return 3

    monkeypatch.setattr(updater, "_cleanup_staging", clean)
    monkeypatch.setattr(updater, "_cleanup_update_images", lambda: None)
    monkeypatch.setattr(updater, "_cleanup_helper_images", lambda progress: None)
    monkeypatch.setattr(updater, "_cleanup_package_cache", lambda **kwargs: 0)
    updater._maintenance(request)
    report = json.loads((updater.updates / "maintenance-status.json").read_text())
    assert report["state"] == "succeeded"
    assert report["freeBytesBefore"] == before
    assert report["freeBytes"] == before + delta
    assert report["freeBytesChange"] == delta
    assert report["reclaimedBytes"] == max(0, delta)


def test_maintenance_skips_mounted_stage(tmp_path, monkeypatch):
    updater = HostUpdater(tmp_path)
    stage = updater.updates / "staging" / OPERATION
    stage.mkdir(parents=True)
    archive = stage / "mediahub-source.tar.gz"
    archive.write_bytes(b"mounted data")
    os.utime(archive, (1, 1))
    os.utime(stage, (1, 1))
    monkeypatch.setattr(updater, "_directory", lambda path, **kwargs: path)
    monkeypatch.setattr(type(stage), "is_mount", lambda path: path == stage)
    assert updater._cleanup_staging() == 0
    assert archive.read_bytes() == b"mounted data"


def test_build_console_streams_output_and_propagates_failed_exit(tmp_path):
    lines = []
    source = tmp_path / "source"
    source.mkdir()
    HostUpdater._stream_build(
        [sys.executable, "-c", "print('#1 CACHED'); print('#2 DONE')", str(source)],
        dict(os.environ),
        lines.extend,
    )
    assert lines == ["#1 CACHED", "#2 DONE"]
    with pytest.raises(host_module.subprocess.CalledProcessError):
        HostUpdater._stream_build(
            [sys.executable, "-c", "import sys; print('build failed'); sys.exit(1)", str(source)],
            dict(os.environ),
            lines.extend,
        )
    assert lines[-1] == "build failed"
    assert list(tmp_path.iterdir()) == [source]


def test_build_console_redacts_secrets_and_bounds_status_size(tmp_path):
    updater = HostUpdater(tmp_path)
    for line in [
        "token=private-token",
        "Authorization: Bearer private-auth",
        "https://user:password@example.com/repo?secret=abc",
        "ghp_private",
        "-----BEGIN PRIVATE KEY-----",
        "private-key-body",
        "-----END PRIVATE KEY-----",
    ]:
        updater._append_log(line)
    output = "\n".join(updater.log_lines)
    for secret in (
        "private-token",
        "private-auth",
        "user:password",
        "abc",
        "ghp_private",
        "private-key-body",
    ):
        assert secret not in output
    for _ in range(100):
        updater._append_log("\u4e00" * 2000)
    assert len(updater.log_lines) == 40
    assert len(json.dumps({"logs": updater.log_lines})) < 60000


class TestUpdater(HostUpdater):
    __test__ = False

    @staticmethod
    def _directory(path, owner=None):
        if not path.is_dir():
            raise ValueError("Missing test directory")
        return path

    @staticmethod
    def _trusted_file(path, limit=65536):
        return path.read_text(encoding="utf-8")

    @staticmethod
    def _atomic_json(path, value, uid=10001, gid=10001):
        path.write_text(json.dumps(value), encoding="utf-8")

    @staticmethod
    def _atomic_text(path, value, uid=0, gid=0):
        path.write_text(value + "\n", encoding="utf-8")

    def _validate_request(self):
        return self.test_request, self.test_manifest, self.test_stage


def fixture(tmp_path, monkeypatch, fail_new_core=False, image_repository=CORE_REPOSITORY):
    root = tmp_path / "mediahub"
    for name in ("updates", "update-backups", "data", "agent"):
        (root / name).mkdir(parents=True, exist_ok=True)
    (root / "data" / "mediahub.db").write_text("configuration", encoding="utf-8")
    (root / "agent" / "state.json").write_text("agent state", encoding="utf-8")
    compose = {
        "name": "mediahub-platform",
        "services": {
            "core": {"image": "sha256:" + "1" * 64},
            "agent": {"image": "sha256:" + "2" * 64},
        },
    }
    (root / "compose.json").write_text(json.dumps(compose), encoding="utf-8")
    (root / "installed-version").write_text("0.3.0\n", encoding="utf-8")
    (root / "update-policy.json").write_text(
        json.dumps(
            {
                "coreRepository": CORE_REPOSITORY,
                "agentRepository": AGENT_REPOSITORY,
            }
        ),
        encoding="utf-8",
    )
    stage = root / "updates" / "staging" / OPERATION
    stage.mkdir(parents=True)
    commands = []

    def runner(args, capture=True):
        commands.append(args)
        if args[:3] == ["docker", "compose", "-f"] and "ps" in args:
            return "container-" + args[-1]
        if args[:2] == ["docker", "inspect"]:
            if args[3] == "{{.Image}}":
                return "sha256:" + "4" * 64
            return "healthy" if "Health" in args[3] else "true"
        if args[:2] == ["docker", "load"]:
            role = "core" if "core" in str(args[-1]) else "agent"
            digit = "3" if role == "core" else "4"
            return "Loaded image ID: sha256:" + digit * 64
        if args[:3] == ["docker", "image", "inspect"]:
            reference = args[-1]
            if "agent" in reference or reference == "sha256:" + "4" * 64:
                return "sha256:" + "4" * 64
            return "sha256:" + "3" * 64
        return ""

    updater = TestUpdater(root, runner=runner, sleeper=lambda _: None)
    # Older image-transaction fixtures use a text sentinel, not a real database.
    monkeypatch.setattr(updater, "_snapshot_database", host_module.shutil.copy2)
    updater.test_request = {
        "schemaVersion": 1,
        "operationId": OPERATION,
        "fromVersion": "0.3.0",
        "toVersion": "0.4.0",
        "stage": f"staging/{OPERATION}",
        "manifestSha256": "f" * 64,
    }
    updater.test_manifest = {
        "schemaVersion": 1,
        "version": "0.4.0",
        "images": {
            "core": image_repository + "@sha256:" + "a" * 64,
            "agent": AGENT_REPOSITORY + "@sha256:" + "b" * 64,
        },
        "bundles": {
            "core": {"name": "mediahub-core-image.tar.gz", "sha256": "c" * 64},
            "agent": {"name": "mediahub-agent-image.tar.gz", "sha256": "d" * 64},
        },
        "updatePolicy": {
            "transactional": True,
            "rollbackRequired": True,
            "mediaIsOutOfScope": True,
        },
    }
    updater.test_stage = stage
    monkeypatch.setattr(host_module.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(
        host_module,
        "fcntl",
        SimpleNamespace(LOCK_EX=1, LOCK_NB=2, flock=lambda *_: None),
    )
    if fail_new_core:
        original_wait = updater._wait

        def wait(service, health=False, timeout=150):
            current = json.loads((root / "compose.json").read_text(encoding="utf-8"))
            new_image = current["services"]["core"]["image"].startswith("mediahub-core:release-")
            if service == "core" and health and new_image:
                raise ValueError("new Core failed health verification")
            return original_wait(service, health, timeout)

        updater._wait = wait
    return updater, root, commands


def test_version_comparison_accepts_only_stable_semantic_versions():
    assert version_key("0.4.0") > version_key("0.3.9")
    for invalid in ("v0.4.0", "0.4", "0.4.0-rc1", "../../etc/passwd"):
        try:
            version_key(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted unsafe version: {invalid}")


@pytest.mark.parametrize(
    "mismatch", [None, "commit", "revision", "project", "reported", "role", "future"]
)
def test_legacy_version_recovery_requires_matching_running_source(tmp_path, monkeypatch, mismatch):
    updater, root, commands = fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(updater, "_trusted_source", lambda: "example/mediahub")
    monkeypatch.setattr(
        updater, "installed_source", lambda: {"repository": "example/mediahub", "commit": "a" * 40}
    )
    request = {"schemaVersion": 3, "fromVersion": "0.5.28", "fromCommit": "a" * 40}
    labels = {
        "org.opencontainers.image.revision": "a" * 40,
        "com.docker.compose.project": "mediahub-platform",
        "com.docker.compose.service": "core",
    }
    versions = {"reported": "0.5.28", "project": "0.5.29"}
    if mismatch == "commit":
        request["fromCommit"] = "b" * 40
    elif mismatch == "revision":
        labels["org.opencontainers.image.revision"] = "b" * 40
    elif mismatch == "project":
        versions["project"] = "0.5.30"
    elif mismatch == "reported":
        versions["reported"] = "0.5.27"
    elif mismatch == "role":
        labels["com.docker.compose.service"] = "agent"

    def runner(args, capture=True):
        commands.append(args)
        if args[:2] == ["docker", "inspect"]:
            return json.dumps(labels)
        if args[:2] == ["docker", "exec"]:
            return json.dumps(versions)
        return "container-core"

    updater.runner = runner
    assert updater._legacy_version_request(
        request, "0.5.32" if mismatch == "future" else "0.5.29"
    ) is (mismatch is None)
    assert not any("stop" in args or "up" in args for args in commands)


def test_unrelated_version_mismatch_is_actionable_and_never_stops_services(tmp_path, monkeypatch):
    updater, root, commands = fixture(tmp_path, monkeypatch)
    updater.test_request["fromVersion"] = "0.2.0"
    updater.process()
    status = json.loads((root / "updates/status.json").read_text())
    assert status["state"] == "failed"
    assert "Installed version does not match" in status["message"]
    assert "refresh-helper" in status["message"]
    assert not any("stop" in args for args in commands)


def test_update_waits_for_app_preparation_then_consumes_request(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    fcntl = pytest.importorskip("fcntl")
    updater, root, commands = fixture(tmp_path, monkeypatch)
    waiting = Event()

    def acquire(handle, flags):
        assert flags == fcntl.LOCK_EX
        waiting.set()
        fcntl.flock(handle, flags)

    monkeypatch.setattr(host_module.fcntl, "flock", acquire)
    monkeypatch.setattr(host_module.fcntl, "LOCK_EX", fcntl.LOCK_EX)
    monkeypatch.setattr(host_module.fcntl, "LOCK_NB", fcntl.LOCK_NB)
    with ThreadPoolExecutor(max_workers=1) as workers:
        with (updater.updates / "host-updater.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            job = workers.submit(updater.process)
            assert waiting.wait(timeout=5)
            assert not commands
        job.result(timeout=10)
    assert (root / "installed-version").read_text().strip() == "0.4.0"
    assert json.loads((updater.updates / "status.json").read_text())["state"] == "succeeded"


def test_successful_transaction_updates_both_images_and_trusted_version(tmp_path, monkeypatch):
    updater, root, commands = fixture(tmp_path, monkeypatch)
    updater.process()

    status = json.loads((root / "updates" / "status.json").read_text(encoding="utf-8"))
    compose = json.loads((root / "compose.json").read_text(encoding="utf-8"))
    assert status["state"] == "succeeded"
    assert status["progress"] == 100
    assert compose["services"]["core"]["image"].startswith("mediahub-core:release-0.4.0-")
    assert compose["services"]["agent"]["image"].startswith("mediahub-agent:release-0.4.0-")
    assert compose["services"]["core"]["pull_policy"] == "never"
    assert compose["services"]["agent"]["pull_policy"] == "never"
    assert (root / "installed-version").read_text(encoding="utf-8") == "0.4.0\n"
    assert (root / "update-backups" / OPERATION / "data" / "mediahub.db").exists()
    assert any(command[:2] == ["docker", "load"] for command in commands)


def test_failed_health_check_restores_previous_configuration(tmp_path, monkeypatch):
    updater, root, _ = fixture(tmp_path, monkeypatch, fail_new_core=True)
    original = (root / "compose.json").read_text(encoding="utf-8")
    updater.process()

    status = json.loads((root / "updates" / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "rolled_back"
    assert json.loads((root / "compose.json").read_text(encoding="utf-8")) == json.loads(original)
    assert (root / "installed-version").read_text(encoding="utf-8") == "0.3.0\n"
    assert (root / "data" / "mediahub.db").read_text(encoding="utf-8") == "configuration"


def test_untrusted_image_repository_is_rejected_before_services_stop(tmp_path, monkeypatch):
    updater, root, commands = fixture(
        tmp_path,
        monkeypatch,
        image_repository="ghcr.io/attacker/untrusted-core",
    )
    updater.process()

    status = json.loads((root / "updates" / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "failed"
    assert "before any running service" in status["message"]
    assert not any("stop" in command for command in commands)
    assert (root / "installed-version").read_text(encoding="utf-8") == "0.3.0\n"


def source_archive(path, entries=None):
    entries = entries or {
        "mediahub-source/pyproject.toml": b'[project]\nversion = "0.4.0"\n',
        "mediahub-source/docker/Dockerfile": b"FROM scratch\n",
        "mediahub-source/docker/Agent.Dockerfile": b"FROM scratch\n",
    }
    with tarfile.open(path, "w:gz") as archive:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


def source_updater(tmp_path, monkeypatch):
    updater, root, commands = fixture(tmp_path, monkeypatch)
    policy = json.loads(updater.policy.read_text())
    policy["sourceRepository"] = "example/mediahub"
    updater.policy.write_text(json.dumps(policy))
    archive = updater.test_stage / "mediahub-source.tar.gz"
    source_archive(archive)
    updater.test_request["schemaVersion"] = 2
    updater.test_manifest = {
        "schemaVersion": 2,
        "version": "0.4.0",
        "source": {
            "name": archive.name,
            "repository": "example/mediahub",
            "commit": "a" * 40,
            "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        },
        "updatePolicy": {
            "transactional": True,
            "rollbackRequired": True,
            "mediaIsOutOfScope": True,
        },
    }
    monkeypatch.setattr(
        host_module.shutil, "disk_usage", lambda _: SimpleNamespace(free=50 * 1024**3)
    )
    return updater, root, commands


def test_source_builds_both_images_before_stopping_and_never_loads_images(tmp_path, monkeypatch):
    updater, root, commands = source_updater(tmp_path, monkeypatch)
    updater.process()
    assert json.loads((root / "updates/status.json").read_text())["state"] == "succeeded"
    builds = [index for index, args in enumerate(commands) if args[:2] == ["docker", "build"]]
    stop = next(index for index, args in enumerate(commands) if "stop" in args)
    assert len(builds) == 2 and max(builds) < stop
    assert not any(args[:2] == ["docker", "load"] for args in commands)
    assert not list(root.glob("source-build-*"))
    assert json.loads((root / "updates/status.json").read_text())["updateMode"] == "full"


def cached_source_updater(tmp_path, monkeypatch):
    updater, root, commands = source_updater(tmp_path, monkeypatch)
    extracted = tmp_path / "fingerprint-source"
    updater._extract_source(updater.test_stage / "mediahub-source.tar.gz", extracted)
    cache = {
        "agentFingerprint": updater._agent_fingerprint(extracted),
        "agentImage": "sha256:" + "4" * 64,
    }
    (root / "agent-build-cache.json").write_text(json.dumps(cache), encoding="utf-8")
    compose = json.loads(updater.compose.read_text())
    compose["services"]["agent"]["image"] = cache["agentImage"]
    updater.compose.write_text(json.dumps(compose), encoding="utf-8")
    return updater, root, commands


@pytest.mark.parametrize("fast", [False, True])
def test_platform_update_never_restarts_managed_plex_or_vpn(tmp_path, monkeypatch, fast):
    factory = cached_source_updater if fast else source_updater
    updater, root, commands = factory(tmp_path, monkeypatch)
    updater.process()
    assert json.loads((root / "updates/status.json").read_text())["state"] == "succeeded"
    mutations = [
        args
        for args in commands
        if args[:2] == ["docker", "compose"]
        and any(action in args for action in ("stop", "up", "down", "restart", "kill", "rm"))
    ]
    assert mutations
    for args in mutations:
        assert "down" not in args and "restart" not in args
        action = "stop" if "stop" in args else "up"
        assert action in args
        services = [
            arg
            for arg in args[args.index(action) + 1 :]
            if arg in {"core", "agent", "plex", "vpn", "gluetun", "seedbox"}
        ]
        assert services and set(services) <= {"core", "agent"}
        if action == "up":
            assert "--no-deps" in args
    assert not any(args[:2] in (["docker", "restart"], ["docker", "stop"]) for args in commands)


def test_unchanged_agent_is_not_built_stopped_recreated_or_snapshotted(tmp_path, monkeypatch):
    updater, root, commands = cached_source_updater(tmp_path, monkeypatch)
    updater.process()
    assert json.loads((root / "updates/status.json").read_text())["state"] == "succeeded"
    builds = [args for args in commands if args[:2] == ["docker", "build"]]
    assert len(builds) == 1 and "mediahub-core:" in builds[0][builds[0].index("--tag") + 1]
    mutations = [
        args
        for args in commands
        if args[:2] == ["docker", "compose"] and ("stop" in args or "up" in args)
    ]
    assert mutations and all("agent" not in args for args in mutations)
    backup = root / "update-backups" / OPERATION
    assert (backup / "data/mediahub.db").is_file()
    assert not (backup / "agent").exists()
    status = json.loads((root / "updates/status.json").read_text())
    assert status["updateMode"] == "fast"
    assert status["changedServices"] == ["core"]
    assert "only Core" in status["updateReason"]
    assert any(step["label"] == "Fast update: build Core only" for step in status["steps"])


@pytest.mark.parametrize("invalid", ["corrupt", "changed", "different-image", "missing-image"])
def test_agent_cache_miss_builds_and_updates_both_roles(tmp_path, monkeypatch, invalid):
    updater, root, commands = cached_source_updater(tmp_path, monkeypatch)
    cache_path = root / "agent-build-cache.json"
    cache = json.loads(cache_path.read_text())
    if invalid == "corrupt":
        cache_path.write_text("invalid json")
    elif invalid == "changed":
        cache["agentFingerprint"] = "0" * 64
        cache_path.write_text(json.dumps(cache))
    elif invalid == "different-image":
        cache["agentImage"] = "sha256:" + "5" * 64
        cache_path.write_text(json.dumps(cache))
    else:
        runner = updater.runner

        def missing_image(args, capture=True):
            if args[:3] == ["docker", "image", "inspect"] and args[-1] == cache["agentImage"]:
                raise ValueError("Image removed")
            return runner(args, capture)

        updater.runner = missing_image
    updater.process()
    assert json.loads((root / "updates/status.json").read_text())["state"] == "succeeded"
    assert len([args for args in commands if args[:2] == ["docker", "build"]]) == 2
    assert any("stop" in args and "agent" in args for args in commands)


def test_core_only_rollback_preserves_running_agent_state(tmp_path, monkeypatch):
    updater, root, commands = cached_source_updater(tmp_path, monkeypatch)
    original_compose = updater.compose.read_bytes()
    original_cache = (root / "agent-build-cache.json").read_bytes()
    wait = updater._wait
    failed = False

    def fail_once(service, health=False, timeout=150):
        nonlocal failed
        if service == "core" and health and not failed:
            failed = True
            (root / "agent/state.json").write_text("Agent continued working")
            raise ValueError("Core unhealthy")
        return wait(service, health, timeout)

    updater._wait = fail_once
    updater.process()
    assert json.loads((root / "updates/status.json").read_text())["state"] == "rolled_back"
    assert updater.compose.read_bytes() == original_compose
    assert (root / "agent-build-cache.json").read_bytes() == original_cache
    assert (root / "agent/state.json").read_text() == "Agent continued working"
    assert not any("agent" in args and ("up" in args or "stop" in args) for args in commands)


@pytest.mark.parametrize("drift", ["running-image", "stopped", "missing-container"])
def test_fast_update_requires_the_verified_agent_to_be_running(tmp_path, monkeypatch, drift):
    updater, root, commands = cached_source_updater(tmp_path, monkeypatch)
    runner = updater.runner

    def drifted(args, capture=True):
        if drift == "missing-container" and args[:2] == ["docker", "compose"] and "ps" in args:
            return ""
        if args[:2] == ["docker", "inspect"]:
            if drift == "running-image" and args[3] == "{{.Image}}":
                return "sha256:" + "9" * 64
            if drift == "stopped" and args[3] == "{{.State.Running}}":
                return "false"
        return runner(args, capture)

    updater.runner = drifted
    updater._wait = lambda *args, **kwargs: None
    updater.process()
    assert json.loads((root / "updates/status.json").read_text())["updateMode"] == "full"
    assert len([args for args in commands if args[:2] == ["docker", "build"]]) == 2


@pytest.mark.parametrize(
    "copy", ["COPY agent/ ./agent/", 'COPY ["agent/", "./agent/"]', "COPY\tagent/ ./agent/"]
)
def test_agent_fingerprint_follows_recipe_inputs_including_new_directories(tmp_path, copy):
    (tmp_path / "docker").mkdir()
    (tmp_path / "agent").mkdir()
    (tmp_path / "apps").mkdir()
    (tmp_path / "agent/main.py").write_text("agent = 1")
    app = tmp_path / "apps/catalog.json"
    app.write_text("old")
    recipe = tmp_path / "docker/Agent.Dockerfile"
    recipe.write_text("FROM python\n" + copy + "\n")
    baseline = HostUpdater._agent_fingerprint(tmp_path)
    assert baseline is not None
    app.write_text("new")
    assert HostUpdater._agent_fingerprint(tmp_path) == baseline
    recipe.write_text(recipe.read_text() + "COPY apps/ ./apps/\n")
    with_apps = HostUpdater._agent_fingerprint(tmp_path)
    assert with_apps != baseline
    app.write_text("newer")
    assert HostUpdater._agent_fingerprint(tmp_path) != with_apps
    before_directory = HostUpdater._agent_fingerprint(tmp_path)
    (tmp_path / "agent/empty").mkdir()
    assert HostUpdater._agent_fingerprint(tmp_path) != before_directory
    before_ignore = HostUpdater._agent_fingerprint(tmp_path)
    (tmp_path / ".dockerignore").write_text("agent/empty\n")
    assert HostUpdater._agent_fingerprint(tmp_path) != before_ignore


@pytest.mark.parametrize(
    "recipe",
    [
        "COPY $INPUT /app/",
        "COPY *.py /app/",
        "COPY --from=builder /output /app/",
        "RUN --mount=type=bind,target=/src build",
        "ONBUILD COPY . /app/",
        "COPY missing /app/",
        "COPY ../outside /app/",
        "ADD https://example.com/code /app/",
        "# escape=`\nCOPY agent /app/",
        "COPY <<EOF /app/code\nexample\nEOF",
    ],
)
def test_unknown_agent_recipe_disables_fast_reuse(tmp_path, recipe):
    (tmp_path / "docker").mkdir()
    (tmp_path / "docker/Agent.Dockerfile").write_text("FROM python\n" + recipe + "\n")
    assert HostUpdater._agent_fingerprint(tmp_path) is None
    assert HostUpdater(tmp_path)._reusable_agent(None) is None


def test_agent_fingerprint_ignores_ui_and_release_version_but_tracks_runtime(tmp_path):
    source = tmp_path / "source"
    for name in ("frontend", "backend/mediahub", "agent", "docker"):
        (source / name).mkdir(parents=True, exist_ok=True)
    files = {
        "pyproject.toml": '[project]\nversion = "0.4.17"\n',
        "backend/mediahub/__init__.py": '__version__ = "0.4.17"\n',
        "backend/mediahub/api.py": "shared = 1\n",
        "agent/main.py": "agent = 1\n",
        "requirements.lock": "dependency==1\n",
        "docker/Agent.Dockerfile": "FROM python\nCOPY pyproject.toml requirements.lock ./\nCOPY backend/ ./backend/\nCOPY agent/ ./agent/\n",
        "frontend/package.json": '{"version":"0.4.17"}',
        "frontend/ui.tsx": "old UI",
        "docker/Dockerfile": "old Core recipe",
    }
    for name, content in files.items():
        (source / name).write_text(content, encoding="utf-8")
    fingerprint = HostUpdater._agent_fingerprint(source)
    for name in ("pyproject.toml", "backend/mediahub/__init__.py", "frontend/package.json"):
        path = source / name
        path.write_text(path.read_text().replace("0.4.17", "0.4.18"), encoding="utf-8")
    (source / "frontend/ui.tsx").write_text("new UI")
    (source / "docker/Dockerfile").write_text("new Core recipe")
    assert HostUpdater._agent_fingerprint(source) == fingerprint
    for name in (
        "agent/main.py",
        "backend/mediahub/api.py",
        "requirements.lock",
        "docker/Agent.Dockerfile",
    ):
        path = source / name
        original = path.read_bytes()
        path.write_bytes(original + b"changed\n")
        assert HostUpdater._agent_fingerprint(source) != fingerprint
        path.write_bytes(original)
    (source / "agent/main.py").unlink()
    assert HostUpdater._agent_fingerprint(source) != fingerprint


def test_failed_source_build_leaves_running_services_and_config_untouched(tmp_path, monkeypatch):
    updater, root, commands = source_updater(tmp_path, monkeypatch)
    original = updater.compose.read_bytes()
    runner = updater.runner

    def fail_build(args, capture=True):
        if args[:2] == ["docker", "build"]:
            raise ValueError("simulated failed build")
        return runner(args, capture)

    updater.runner = fail_build
    updater.process()
    assert not any("stop" in args for args in commands)
    assert updater.compose.read_bytes() == original
    assert updater.installed_version.read_text().strip() == "0.3.0"
    assert json.loads((root / "updates/status.json").read_text())["state"] == "failed"
    assert not list(root.glob("source-build-*"))


def test_source_failed_health_rolls_back(tmp_path, monkeypatch):
    updater, root, _ = source_updater(tmp_path, monkeypatch)
    original = updater.compose.read_bytes()
    wait = updater._wait

    def fail_new(service, health=False, timeout=150):
        current = json.loads(updater.compose.read_text())
        if service == "core" and current["services"]["core"]["image"] == "sha256:" + "3" * 64:
            raise ValueError("new source image unhealthy")
        return wait(service, health, timeout)

    updater._wait = fail_new
    updater.process()
    assert updater.compose.read_bytes() == original
    assert json.loads((root / "updates/status.json").read_text())["state"] == "rolled_back"
    assert updater.installed_version.read_text().strip() == "0.3.0"


@pytest.mark.parametrize(
    "name",
    [
        "../escape",
        "/absolute",
        "mediahub-source/../../escape",
        "mediahub-source/a\\b",
        "other/file",
    ],
)
def test_source_archive_rejects_path_escapes(tmp_path, name):
    archive = tmp_path / "source.tar.gz"
    source_archive(archive, {name: b"unsafe"})
    with pytest.raises(ValueError):
        HostUpdater._extract_source(archive, tmp_path / "unpacked")


@pytest.mark.parametrize(
    "kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.FIFOTYPE]
)
def test_source_archive_rejects_links_and_devices(tmp_path, kind):
    path = tmp_path / "source.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo("mediahub-source/unsafe")
        info.type = kind
        info.linkname = "/etc/passwd"
        archive.addfile(info)
    with pytest.raises(ValueError):
        HostUpdater._extract_source(path, tmp_path / "unpacked")


def test_source_untrusted_repository_stops_before_build_or_service_changes(tmp_path, monkeypatch):
    updater, root, commands = source_updater(tmp_path, monkeypatch)
    updater.test_manifest["source"]["repository"] = "attacker/repo"
    updater.process()
    assert not any("stop" in args or "build" in args for args in commands)
    assert json.loads((root / "updates/status.json").read_text())["state"] == "failed"


def test_source_request_is_revalidated_and_claimed_by_host(tmp_path, monkeypatch):
    updater, root, _ = source_updater(tmp_path, monkeypatch)
    manifest = updater.test_stage / "mediahub-source-release.json"
    manifest.write_text(json.dumps(updater.test_manifest))
    request = {**updater.test_request, "manifestSha256": host_module.sha256(manifest)}
    request_path = root / "updates/request.json"
    request_path.write_text(json.dumps(request))
    actual, actual_manifest, stage = HostUpdater._validate_request(updater)
    assert actual == request and actual_manifest == updater.test_manifest
    assert stage == updater.test_stage
    assert not request_path.exists()
    assert (root / "updates" / f"running-{OPERATION}.json").exists()


def test_source_low_space_does_not_stop_services(tmp_path, monkeypatch):
    updater, root, commands = source_updater(tmp_path, monkeypatch)
    monkeypatch.setattr(host_module.shutil, "disk_usage", lambda _: SimpleNamespace(free=1024))
    updater.process()
    status = json.loads((root / "updates/status.json").read_text())
    assert status["state"] == "failed"
    assert "0.00 GiB free" in status["message"]
    assert "8 GiB required" in status["message"]
    assert not any("stop" in args or "build" in args for args in commands)


def test_source_archive_rejects_duplicate_files(tmp_path):
    path = tmp_path / "source.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        for _ in range(2):
            info = tarfile.TarInfo("mediahub-source/duplicate")
            info.size = 1
            archive.addfile(info, io.BytesIO(b"a"))
    with pytest.raises(ValueError):
        HostUpdater._extract_source(path, tmp_path / "unpacked")


def test_source_build_client_does_not_inherit_host_credentials(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.setenv("GITHUB_TOKEN", "test-token-must-not-reach-build")
    monkeypatch.setenv("DOCKER_CONFIG", "/root/secret-registry-config")
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(host_module.subprocess, "run", run)
    HostUpdater._run(["docker", "build", "--tag", "test:source", str(source)], capture=False)
    _, options = calls[0]
    assert options["timeout"] == 1800
    assert "GITHUB_TOKEN" not in options["env"]
    assert options["env"]["DOCKER_CONFIG"] == str(tmp_path / "docker-client")
    assert options["env"]["DOCKER_HOST"] == "unix:///var/run/docker.sock"
    assert options["stdout"] == host_module.subprocess.DEVNULL
    assert options["stderr"] == host_module.subprocess.DEVNULL


@pytest.mark.skipif(os.name == "nt", reason="Runtime image permissions require POSIX modes")
def test_extracted_source_is_readable_by_non_root_runtime_under_private_umask(tmp_path):
    workspace = tmp_path / "private-build"
    workspace.mkdir(mode=0o700)
    archive = workspace / "source.tar.gz"
    source_archive(archive)
    old_mask = os.umask(0o077)
    try:
        HostUpdater._extract_source(archive, workspace / "source")
    finally:
        os.umask(old_mask)
    assert stat.S_IMODE(workspace.stat().st_mode) == 0o700
    for path in (workspace / "source").rglob("*"):
        assert stat.S_IMODE(path.stat().st_mode) == (0o755 if path.is_dir() else 0o644)


def test_configuration_copy_preserves_ownership_of_directories_and_files(tmp_path, monkeypatch):
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    (source / "private").mkdir(parents=True)
    (source / "private/token").write_text("test-only")
    host_module.shutil.copytree(source, destination)
    calls = []
    monkeypatch.setattr(
        host_module.os,
        "chown",
        lambda path, uid, gid, **kwargs: calls.append((path, uid, gid, kwargs)),
        raising=False,
    )
    HostUpdater._copy_ownership(source, destination)
    assert {call[0] for call in calls} == {
        destination,
        destination / "private",
        destination / "private/token",
    }
    for path, uid, gid, kwargs in calls:
        expected = (source / path.relative_to(destination)).stat()
        assert (uid, gid) == (expected.st_uid, expected.st_gid)
        assert kwargs == {"follow_symlinks": False}


def test_source_image_smoke_failure_never_stops_existing_services(tmp_path, monkeypatch):
    updater, root, commands = source_updater(tmp_path, monkeypatch)
    original = updater.compose.read_bytes()
    runner = updater.runner

    def fail_smoke(args, capture=True):
        if args[:2] == ["docker", "run"]:
            raise ValueError("simulated unreadable runtime source")
        return runner(args, capture)

    updater.runner = fail_smoke
    updater.process()
    assert not any("stop" in args for args in commands)
    assert updater.compose.read_bytes() == original
    assert updater.installed_version.read_text().strip() == "0.3.0"
    assert json.loads((root / "updates/status.json").read_text())["state"] == "failed"


def test_same_version_commit_update_and_duplicate_rejection(tmp_path, monkeypatch):
    updater, root, commands = source_updater(tmp_path, monkeypatch)
    updater.installed_version.write_text("0.4.0")
    updater.test_request.update(schemaVersion=3, fromVersion="0.4.0", fromCommit="b" * 40)
    updater.test_manifest["schemaVersion"] = 3
    updater.write_installed_source({"repository": "example/mediahub", "commit": "b" * 40})
    updater.process()
    assert updater.installed_source()["commit"] == "a" * 40
    assert json.loads((root / "updates/status.json").read_text())["state"] == "succeeded"
    commands.clear()
    updater.test_request["fromCommit"] = "a" * 40
    updater.process()
    assert json.loads((root / "updates/status.json").read_text())["state"] == "failed"
    assert not any("stop" in args for args in commands)


def test_commit_marker_preserved_when_new_source_fails_health(tmp_path, monkeypatch):
    updater, root, commands = source_updater(tmp_path, monkeypatch)
    updater.installed_version.write_text("0.4.0")
    updater.test_request.update(schemaVersion=3, fromVersion="0.4.0", fromCommit="b" * 40)
    updater.test_manifest["schemaVersion"] = 3
    updater.write_installed_source({"repository": "example/mediahub", "commit": "b" * 40})
    wait = updater._wait
    failed = False

    def fail_once(service, health=False, timeout=150):
        nonlocal failed
        if service == "core" and health and not failed:
            failed = True
            raise ValueError("New core failed")
        return wait(service, health, timeout)

    updater._wait = fail_once
    updater.process()
    assert json.loads((root / "updates/status.json").read_text())["state"] == "rolled_back"
    assert updater.installed_source()["commit"] == "b" * 40
    assert updater.installed_version.read_text() == "0.4.0"


def test_schema3_request_is_validated_before_becoming_running(tmp_path, monkeypatch):
    updater, root, commands = source_updater(tmp_path, monkeypatch)
    request = dict(updater.test_request, schemaVersion=3, fromCommit="b" * 40)
    manifest = dict(updater.test_manifest, schemaVersion=3)
    manifest_path = updater.test_stage / "mediahub-source-release.json"
    manifest_path.write_text(json.dumps(manifest))
    request["manifestSha256"] = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    request_path = root / "updates/request.json"
    request_path.write_text(json.dumps(request))
    accepted, source, stage = HostUpdater._validate_request(updater)
    assert accepted["fromCommit"] == "b" * 40
    assert source["schemaVersion"] == 3
    assert not request_path.exists()
    del request["fromCommit"]
    request_path.write_text(json.dumps(request))
    with pytest.raises(ValueError, match="Unexpected update request fields"):
        HostUpdater._validate_request(updater)


def test_commit_request_rejects_stale_installed_commit_before_stopping(tmp_path, monkeypatch):
    updater, root, commands = source_updater(tmp_path, monkeypatch)
    updater.test_request.update(schemaVersion=3, fromCommit="b" * 40)
    updater.test_manifest["schemaVersion"] = 3
    updater.write_installed_source({"repository": "example/mediahub", "commit": "c" * 40})
    updater.process()
    assert json.loads((root / "updates/status.json").read_text())["state"] == "failed"
    assert not any("stop" in args for args in commands)


def test_cleanup_preserves_current_rollback_container_and_foreign_images(tmp_path):
    updater = TestUpdater(tmp_path)
    updater.backups.mkdir()
    ids = {
        name: "sha256:" + char * 64
        for name, char in zip(["current", "rollback", "container", "old", "foreign"], "abcde")
    }
    updater.compose.write_text(
        json.dumps(
            {"services": {"core": {"image": ids["current"]}, "agent": {"image": ids["current"]}}}
        )
    )
    backup = updater.backups / OPERATION
    backup.mkdir()
    (backup / "compose.json").write_text(
        json.dumps(
            {"services": {"core": {"image": ids["rollback"]}, "agent": {"image": ids["rollback"]}}}
        )
    )
    rows = [
        {"ID": image, "Repository": "mediahub-core", "Tag": "source-0.4.29-" + str(i) * 12}
        for i, image in enumerate(ids.values())
    ]
    rows.append({"ID": ids["foreign"], "Repository": "other-app", "Tag": "keep"})
    deleted = []

    def command(*args):
        if args[:3] == ("docker", "image", "inspect"):
            return (
                ids["old"] if args[-1] == "mediahub-core:source-0.4.29-333333333333" else args[-1]
            )
        if args[:3] == ("docker", "ps", "-aq"):
            return "container-id"
        if args[:2] == ("docker", "inspect"):
            return ids["container"]
        if args[:3] == ("docker", "image", "ls"):
            return "\n".join(json.dumps(row) for row in rows)
        if args[:3] == ("docker", "image", "rm"):
            deleted.extend(args[3:])
            return ""
        raise AssertionError(args)

    updater.command = command
    updater._cleanup_update_images()
    assert deleted == [ids["old"]]


def test_cleanup_failure_cannot_change_verified_update_to_failed(tmp_path, monkeypatch):
    updater = TestUpdater(tmp_path)
    updater.backups.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    states = []
    updater.target = "0.4.29"
    updater.status = lambda state, *args: states.append(state)

    def fail():
        raise RuntimeError("private diagnostic")

    monkeypatch.setattr(updater, "_cleanup_update_images", fail)
    updater._cleanup_after_success(stage)
    assert states == ["succeeded"]
    assert "private diagnostic" not in "\n".join(updater.log_lines)
    assert any("cleanup" in line for line in updater.log_lines)


@pytest.mark.parametrize("rollback", [False, True])
def test_update_and_rollback_preserve_live_storage_socket(tmp_path, monkeypatch, rollback):
    import socket

    updater, root, _ = fixture(tmp_path, monkeypatch, fail_new_core=rollback)
    runtime = root / "data/storage-control"
    runtime.mkdir()
    path = runtime / "service.sock"
    # AF_UNIX limits the address length even when the test root is nested.
    monkeypatch.chdir(runtime)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(path.name)
        listener.listen(1)
        identity = path.stat().st_ino
        updater.process()
        status = json.loads((root / "updates/status.json").read_text())
        assert status["state"] == ("rolled_back" if rollback else "succeeded")
        assert path.stat().st_ino == identity
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(path.name)
            connection, _ = listener.accept()
            connection.close()
        assert not (root / "update-backups" / OPERATION / "data/storage-control").exists()
        assert (root / "data/mediahub.db").read_text() == "configuration"


def test_failed_snapshot_keeps_private_diagnostics_without_public_secret(tmp_path, monkeypatch):
    updater, root, _ = fixture(tmp_path, monkeypatch)

    def fail(backup):
        raise OSError("synthetic-sensitive-detail")

    monkeypatch.setattr(updater, "_copy_configuration", fail)
    updater.process()
    log = root / "update-diagnostics/last-failure.log"
    assert "synthetic-sensitive-detail" in log.read_text()
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert stat.S_IMODE(log.parent.stat().st_mode) == 0o700
    status = (root / "updates/status.json").read_text()
    assert "synthetic-sensitive-detail" not in status
    assert "private diagnostics saved" in status
    assert json.loads(status)["state"] == "rolled_back"


def test_sqlite_snapshot_keeps_committed_wal_and_ignores_new_sidecars(tmp_path, monkeypatch):
    import sqlite3

    source, target = tmp_path / "data", tmp_path / "backup"
    source.mkdir()
    database = source / "mediahub.db"
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE saved (value TEXT)")
        connection.execute("INSERT INTO saved VALUES ('preserved')")
        connection.commit()
        original = HostUpdater._copy_ownership

        def concurrent_sidecar(source, destination, excluded):
            # Reproduce the actual failure: a source SHM appears after copytree.
            (source / "new-file-shm").write_text("not part of the snapshot")
            original(source, destination, excluded)

        monkeypatch.setattr(HostUpdater, "_copy_ownership", staticmethod(concurrent_sidecar))
        HostUpdater(tmp_path)._copy_state(source, target, "data")
        with sqlite3.connect(target / "mediahub.db") as restored:
            assert restored.execute("SELECT value FROM saved").fetchall() == [("preserved",)]
            assert restored.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert not (target / "mediahub.db-shm").exists()
    assert not (target / "mediahub.db-wal").exists()


@pytest.mark.parametrize("failures,expected,attempts", [(1, "succeeded", 2), (9, "rolled_back", 3)])
def test_snapshot_transient_failure_retries_with_same_operation(
    tmp_path, monkeypatch, failures, expected, attempts
):
    updater, root, commands = fixture(tmp_path, monkeypatch)
    original = updater._copy_configuration
    calls = []

    def snapshot(backup):
        calls.append(backup)
        if len(calls) <= failures:
            raise FileNotFoundError(2, "temporary SQLite sidecar")
        original(backup)

    monkeypatch.setattr(updater, "_copy_configuration", snapshot)
    updater.process()
    status = json.loads((root / "updates/status.json").read_text())
    assert status["state"] == expected
    assert status["operationId"] == OPERATION
    assert status["attempt"] == attempts
    assert len(calls) == attempts
    assert any("Retrying automatically" in line for line in status["logs"])
    assert (root / "data/mediahub.db").read_text() == "configuration"


def test_failed_health_retries_only_after_successful_rollback(tmp_path, monkeypatch):
    updater, root, _ = fixture(tmp_path, monkeypatch)
    original = updater._wait
    count = [0]

    def wait(service, health=False, **kwargs):
        compose = json.loads(updater.compose.read_text())
        if service == "core" and health and ":release-" in compose["services"]["core"]["image"]:
            count[0] += 1
            if count[0] < 3:
                raise host_module.HealthVerificationError("temporary probe failure")
        return original(service, health=health, **kwargs)

    monkeypatch.setattr(updater, "_wait", wait)
    updater.process()
    assert json.loads((root / "updates/status.json").read_text())["state"] == "succeeded"
    assert count[0] == 3
    assert (root / f"data.failed-{OPERATION}").is_dir()
    assert (root / f"data.failed-{OPERATION}-attempt-2").is_dir()


def test_failed_rollback_never_retries(tmp_path, monkeypatch):
    updater, root, _ = fixture(tmp_path, monkeypatch)
    snapshot = []

    def fail(backup):
        snapshot.append(backup)
        raise FileNotFoundError(2, "temporary")

    monkeypatch.setattr(updater, "_copy_configuration", fail)
    monkeypatch.setattr(
        updater,
        "_wait",
        lambda *args, **kwargs: (_ for _ in ()).throw(host_module.HealthVerificationError()),
    )
    with pytest.raises(host_module.HealthVerificationError):
        updater.process()
    assert len(snapshot) == 1
    assert json.loads((root / "updates/status.json").read_text())["state"] == "failed"


def test_large_image_inventory_keeps_bounded_output_without_truncation(monkeypatch):
    output = "x" * 105000
    monkeypatch.setattr(
        host_module.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=output)
    )
    assert HostUpdater._run_command(["docker", "image", "ls"], True, None) == output
    with pytest.raises(ValueError, match="safety limit"):
        HostUpdater._run_command(["docker", "inspect"], True, None)
    output = "x" * (8 * 1024**2 + 1)
    with pytest.raises(ValueError, match="safety limit"):
        HostUpdater._run_command(["docker", "image", "ls"], True, None)


def test_package_cleanup_keeps_partial_unknown_and_symlink_targets(tmp_path, monkeypatch):
    root = tmp_path / "archives"
    root.mkdir()
    (root / "old.deb").write_bytes(b"downloaded package")
    (root / "keep.txt").write_text("keep")
    (root / "partial").mkdir()
    (root / "partial/new.deb").write_bytes(b"in progress")
    outside = tmp_path / "outside.deb"
    outside.write_bytes(b"keep")
    (root / "linked.deb").symlink_to(outside)
    (root / "directory.deb").mkdir()
    monkeypatch.setattr(host_module, "APT_ARCHIVES", root)
    updater = HostUpdater(tmp_path)
    monkeypatch.setattr(updater, "_directory", lambda path, **kwargs: path)
    assert updater._cleanup_package_cache() == 1
    assert not (root / "old.deb").exists()
    assert outside.read_bytes() == b"keep"
    assert (root / "linked.deb").is_symlink()
    assert (root / "directory.deb").is_dir()
    assert (root / "partial/new.deb").read_bytes() == b"in progress"
    assert (root / "keep.txt").exists()
    assert updater._cleanup_package_cache() == 0


def test_package_cleanup_respects_active_apt_lock(tmp_path, monkeypatch):
    import subprocess

    root = tmp_path / "archives"
    root.mkdir()
    (root / "package.deb").write_bytes(b"keep")
    monkeypatch.setattr(host_module, "APT_ARCHIVES", root)
    updater = HostUpdater(tmp_path)
    monkeypatch.setattr(updater, "_directory", lambda path, **kwargs: path)
    # A separate process is required: POSIX record locks are per process.
    script = "import fcntl,sys; f=open(sys.argv[1],'w'); fcntl.lockf(f,fcntl.LOCK_EX); print('locked',flush=True); sys.stdin.read()"
    with subprocess.Popen(
        [sys.executable, "-c", script, str(root / "lock")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert proc.stdout.readline().strip() == "locked"
            with pytest.raises(BlockingIOError):
                updater._cleanup_package_cache()
            assert (root / "package.deb").exists()
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)


@pytest.mark.parametrize("existing", [False, True])
def test_package_cache_access_is_narrow_and_idempotent(tmp_path, monkeypatch, existing):
    directory = tmp_path / "service.d"
    if existing:
        directory.mkdir()
        (directory / "custom.conf").write_text("[Service]\nProtectHome=true\n")
    calls = []
    updater = HostUpdater(tmp_path, runner=lambda args, **kw: calls.append(args) or "")
    monkeypatch.setattr(updater, "_directory", lambda path, **kwargs: path)
    monkeypatch.setattr(updater, "_trusted_file", lambda path: path.read_text())
    monkeypatch.setattr(updater, "_atomic_text", lambda path, value: path.write_text(value))
    updater.install_cleanup_access(directory)
    updater.install_cleanup_access(directory)
    assert (
        directory / "package-cache.conf"
    ).read_text() == "[Service]\nReadWritePaths=-/var/cache/apt/archives\n"
    if existing:
        assert (directory / "custom.conf").read_text() == "[Service]\nProtectHome=true\n"
    assert calls == [["systemctl", "daemon-reload"]] * 2
    (directory / "package-cache.conf").write_text("[Service]\nPrivateNetwork=true\n")
    with pytest.raises(ValueError, match="unrelated"):
        updater.install_cleanup_access(directory)


@pytest.mark.parametrize("command", ["builder", "buildx"])
def test_cache_prune_cannot_remove_other_apps_cache(monkeypatch, command):
    def unexpected(*args, **kwargs):
        pytest.fail("No shared builder cache operation is allowed")

    monkeypatch.setattr(host_module.subprocess, "run", unexpected)
    with pytest.raises(ValueError, match="Unscoped"):
        HostUpdater._run(["docker", command, "prune", "--all", "--force"], capture=False)


def test_retention_keeps_operator_and_unmarked_backups(tmp_path, monkeypatch):
    updater = HostUpdater(tmp_path)
    updater.backups.mkdir()
    monkeypatch.setattr(updater, "status", lambda *args: None)
    monkeypatch.setattr(updater, "_trusted_file", lambda path, limit: path.read_text())
    monkeypatch.setattr(updater, "_cleanup_update_images", lambda: None)
    monkeypatch.setattr(updater, "_cleanup_helper_images", lambda: None)
    stage = tmp_path / "operation-staging"
    stage.mkdir()
    owned = []
    for stamp, key in enumerate("abc", start=10):
        folder = updater.backups / (key * 32)
        folder.mkdir()
        (folder / ".mediahub-rollback").write_text(folder.name)
        os.utime(folder, (stamp, stamp))
        owned.append(folder)
    for name in ["operator-backup", "d" * 32]:
        manual = updater.backups / name
        manual.mkdir()
        (manual / "keep").write_text("manual backup")
        os.utime(manual, (1, 1))
    updater._cleanup_after_success(stage)
    assert not owned[0].exists()
    assert all(p.exists() for p in owned[1:])
    for name in ["operator-backup", "d" * 32]:
        assert (updater.backups / name / "keep").read_text() == "manual backup"
