import asyncio
import copy
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mediahub.apps.storage_copy import StorageCopyCommand
from mediahub.errors import DomainError
from pydantic import ValidationError
from test_container_apps import inspected_container, runtime_and_spec

from agent.install_files import save_json
from agent.storage_copy import NAME, AppDataCopy

OLD = "a" * 64
NEW = "b" * 64
CHECK = dict(action="check", storageId="second", folder="Bibliotek")
pytestmark = pytest.mark.skipif(os.name != "posix", reason="Linux storage controller")


class Engine:
    def __init__(self, plan):
        self.rows = {}
        self.calls = []
        self.fail = ""
        self.rows[OLD] = self.make(plan, OLD, NAME)

    def make(self, plan, key, name):
        return {
            **inspected_container(plan),
            "Id": key,
            "Name": "/" + name,
            "State": {"Status": "exited", "Running": False},
        }

    async def __call__(self, method, path, body=None, missing=False):
        self.calls.append((method, path))
        if path == "/containers/json?all=1":
            return list(self.rows.values())
        if path.startswith("/containers/create?"):
            if self.fail == "create":
                raise OSError()
            identity = NEW if NEW not in self.rows else "c" * 64
            self.rows[identity] = self.make({"container": body}, identity, path.split("=")[1])
            if self.fail == "lost-create":
                raise OSError("reply lost")
            if self.fail == "foreign-create":
                self.rows[identity]["Config"]["Labels"].pop("org.mediahub.storage.handover")
                raise OSError("wrong label")
            return {"Id": identity}
        key = path.split("/")[2].split("?")[0]
        if method == "GET":
            result = next(
                (x for x in self.rows.values() if key == x["Id"] or "/" + key == x["Name"]), None
            )
            assert result or missing
            return copy.deepcopy(result)
        if method == "DELETE":
            assert path.endswith("?force=false&v=false")
            assert not self.rows[key]["State"]["Running"]
            if self.fail == "remove" and key == OLD:
                raise OSError()
            del self.rows[key]
            if self.fail == "lost" and key == OLD:
                raise OSError("reply lost")
            return {}
        assert method == "POST" and "/rename?name=" in path
        if key == NEW and self.fail in {"rename", "crash"}:
            if self.fail == "crash":
                raise asyncio.CancelledError
            raise OSError()
        target = "/" + path.split("=")[1]
        assert all(r["Name"] != target for r in self.rows.values())
        self.rows[key]["Name"] = target
        return {}


@pytest.fixture
def scenario(tmp_path):
    uid = os.geteuid() or 1000
    runtime, spec = runtime_and_spec(tmp_path, "jellyfin", uid=uid)
    policy = json.loads(runtime.policy_file.read_text())
    other = tmp_path / "other"
    other.mkdir()
    policy["storage"]["second"] = {"kind": "appdata", "path": str(other), "label": "Data"}
    runtime.policy_file.write_text(json.dumps(policy))
    plan = asyncio.run(runtime.build_plan(spec))
    plan.update(desiredRunning=False, imageId="sha256:" + "a" * 64)
    plan["container"]["Image"] = plan["imageId"]
    runtime.request = engine = Engine(plan)
    save_json(runtime.record_path("jellyfin"), plan)
    source = tmp_path / "appdata" / NAME
    source.mkdir(mode=0o700)
    (source / "cache").mkdir()
    (source / "secret-example.xml").write_text("private-or-database")
    (source / "cache" / "tile").write_bytes(b"example")
    if os.geteuid() == 0:
        for path in [source, *source.rglob("*")]:
            os.chown(path, uid, 1000)
    return SimpleNamespace(
        apps=runtime,
        engine=engine,
        plan=plan,
        s=source,
        d=other / (NAME + "-Bibliotek"),
        copy=runtime.storage_copy,
    )


def call(c, action="check", extra=None):
    data = (
        dict(CHECK)
        if action == "check"
        else {"action": action, "operationId": c.load()["operationId"]}
    )
    if action in ("copy", "activate", "recover"):
        data["confirm"] = True
        if action != "recover":
            data["sha256"] = c.load()["sha256"]
    data.update(extra or {})

    async def execute():
        await c.submit(StorageCopyCommand(**data))
        if c.task and not c.task.done():
            await c.task
        result = c.report()
        assert "secret-example" not in json.dumps(
            result
        ) and "private-or-database" not in json.dumps(result)
        return result

    return asyncio.run(execute())


def prepared(s):
    preview = call(s.copy)
    assert preview["phase"] == "review", preview
    assert preview["files"] == 2 and preview["requiredBytes"] > preview["bytes"]
    assert preview["freeBytes"] >= preview["requiredBytes"]
    assert not s.d.exists()
    result = call(s.copy, "copy")
    assert result["phase"] == "ready", result
    assert result["copySha256"] == preview["sha256"]
    assert s.apps.record("jellyfin") == s.plan
    assert list(s.engine.rows) == [OLD]
    return result


def test_separate_check_copy_activation_restart_and_upgrade(scenario):
    from mediahub.apps.containers import ContainerInstallation

    s = scenario
    prepared(s)
    c = AppDataCopy(s.apps)
    assert asyncio.run(c.status())["job"]["phase"] == "ready"
    result = call(c, "activate")
    assert result["phase"] == "complete", result
    assert list(s.engine.rows) == [NEW]
    assert not s.engine.rows[NEW]["State"]["Running"]
    assert not any("/start" in path or "/stop" in path for _, path in s.engine.calls)
    latest = s.apps.record("jellyfin")
    assert latest["desiredRunning"] is False
    assert latest["installation"]["storageIds"]["appdata"] == "second"
    assert latest["imageId"] == s.plan["imageId"]
    assert (s.d / "secret-example.xml").read_text() == (s.s / "secret-example.xml").read_text()
    rebuilt = asyncio.run(
        s.apps.build_plan(ContainerInstallation.model_validate(latest["installation"]))
    )
    assert latest["planDigest"] == rebuilt["planDigest"]
    assert rebuilt["appDataFolder"] == "Bibliotek"
    assert rebuilt["container"]["HostConfig"] == latest["container"]["HostConfig"]
    asyncio.run(s.apps.prepare_storage("jellyfin", latest["container"], create_config=False))
    assert asyncio.run(s.apps.status("jellyfin"))["activeAppDataId"] == "second"
    assert not c.pending()


@pytest.mark.parametrize("stage", ["review", "ready"])
def test_cancel_before_activation_keeps_original(scenario, stage):
    s = scenario
    if stage == "review":
        call(s.copy)
    else:
        prepared(s)
    assert call(s.copy, "cancel")["phase"] == "cancelled"
    assert (s.s / "cache" / "tile").read_bytes() == b"example"
    assert list(s.engine.rows) == [OLD]
    assert all(method == "GET" for method, _ in s.engine.calls)
    assert s.apps.record("jellyfin") == s.plan


@pytest.mark.parametrize("failure", ["create", "rename", "remove", "lost", "crash", "lost-create"])
def test_failed_handover_restores_original_or_recognizes_commit(scenario, failure):
    s = scenario
    prepared(s)
    s.engine.fail = failure
    if failure == "crash":
        with pytest.raises(asyncio.CancelledError):
            call(s.copy, "activate")
        reboot = AppDataCopy(s.apps)
        assert asyncio.run(reboot.status())["job"]["phase"] == "recovery"
        with pytest.raises(DomainError, match="recovery"):
            s.apps.record("jellyfin")
        s.engine.fail = ""
        result = call(reboot, "recover")
    else:
        result = call(s.copy, "activate")
    assert not s.copy.pending()
    if failure == "lost":
        assert list(s.engine.rows) == [NEW] and result["phase"] == "complete"
    else:
        assert result["phase"] == "restored", result
        assert list(s.engine.rows) == [OLD] and s.engine.rows[OLD]["Name"] == "/" + NAME
        assert s.apps.record("jellyfin") == s.plan
    assert (s.s / "secret-example.xml").read_text() == (s.d / "secret-example.xml").read_text()


@pytest.mark.parametrize(
    "failure",
    ["source", "dest", "mount", "owner", "running", "intent", "new-id", "other", "policy"],
)
def test_recheck_at_activation_refuses_drift(scenario, failure):
    s = scenario
    prepared(s)
    if failure == "source":
        (s.s / "cache" / "tile").write_text("edited")
    if failure == "dest":
        (s.d / "secret-example.xml").write_text("corrupt")
    if failure == "mount":
        s.apps.storage_control.storage_verified.return_value = False
    if failure == "owner":
        s.engine.rows[OLD]["Config"]["Labels"]["org.mediahub.installation"] = "unrelated"
    if failure == "running":
        s.engine.rows[OLD]["State"]["Running"] = True
    if failure == "intent":
        save_json(s.apps.record_path("jellyfin"), {**s.plan, "desiredRunning": True})
    if failure == "new-id":
        s.engine.rows[OLD]["Id"] = "f" * 64
    if failure == "other":
        s.engine.rows["e" * 64] = {
            "Id": "e" * 64,
            "Name": "/other",
            "Mounts": [{"Type": "bind", "Source": str(s.d)}],
        }
    if failure == "policy":
        policy = json.loads(s.apps.policy_file.read_text())
        policy["storage"]["second"]["label"] = "Changed"
        s.apps.policy_file.write_text(json.dumps(policy))
    assert call(s.copy, "activate")["phase"] == "failed"
    assert not any(method != "GET" for method, _ in s.engine.calls)
    assert s.s.is_dir()


def test_nonempty_target_and_unapproved_destination_do_not_start(scenario):
    s = scenario
    s.d.mkdir(mode=0o700)
    (s.d / ".private").write_text("kept")
    assert call(s.copy)["phase"] == "failed"
    assert (s.d / ".private").read_text() == "kept"
    assert call(s.copy, extra={"storageId": "movies"})["phase"] == "failed"
    assert not any(method != "GET" for method, _ in s.engine.calls)


def test_wrong_review_replay_and_busy(scenario):
    s = scenario
    prepared(s)
    for action, values in [
        ("activate", {"sha256": "0" * 64}),
        ("copy", {}),
        ("activate", {"operationId": "3" * 32}),
        ("check", {}),
    ]:
        with pytest.raises(DomainError):
            call(s.copy, action, values)
    assert s.apps.record("jellyfin") == s.plan


@pytest.mark.parametrize(
    "fields",
    [
        {"source": "/data"},
        {"folder": "../escape"},
        {"folder": "a.b"},
        {"folder": "x/y"},
        {"host": "other"},
        {"confirm": True},
        {"operationId": "1" * 32},
    ],
)
def test_command_rejects_noncanonical_values(fields):
    with pytest.raises(ValidationError):
        StorageCopyCommand(**{**CHECK, **fields})


def test_https_registered_admin_and_explicit_csrf(logged_in):
    from mediahub.db import InstallationState, User
    from sqlalchemy import select

    svc = logged_in.app.state.services
    with svc.sessions.begin() as db:
        db.scalar(select(InstallationState)).setup_completed = True
    agent = SimpleNamespace(
        config=SimpleNamespace(agent_url="https://192.168.1.110:18767"),
        trusted_transport=True,
        request=AsyncMock(return_value={"state": "accepted"}),
    )
    calls = []

    def client(host):
        calls.append(host)
        return agent

    svc.hosts.client = client
    url = "https://127.0.0.1:18765/api/v1/container-apps/"
    route = url + "jellyfin/storage-copy"
    assert logged_in.get(route).json()["data"] == {"installed": False}
    assert logged_in.post(route, json=CHECK).status_code == 409
    assert not calls
    spec = {"app": "jellyfin", "hostId": "approved", "storageIds": {"appdata": "config"}}
    assert (
        logged_in.post(
            url + "install", json={"installation": spec, "confirmedPlanDigest": "a" * 64}
        ).status_code
        == 202
    )
    assert logged_in.post(route, headers={"X-MediaHub-CSRF": "bad"}, json=CHECK).status_code == 403
    assert logged_in.get(route.replace("https:", "http:")).status_code == 403
    assert logged_in.post(route, json={**CHECK, "hostId": "other"}).status_code == 422
    assert logged_in.get(route).json()["data"]["appId"]
    assert logged_in.post(route, json=CHECK).status_code == 202
    assert agent.request.await_args.args == (
        "POST",
        "/v1/container-apps/jellyfin/storage-copy",
        CHECK,
    )
    assert set(calls) == {"approved"}
    with svc.sessions.begin() as db:
        db.scalar(select(User).where(User.username == "tester")).role = "user"
    assert logged_in.get(route).status_code == 403
    assert logged_in.post(route, json=CHECK).status_code == 403


def test_unknown_staging_container_is_never_deleted(scenario):
    s = scenario
    prepared(s)
    s.engine.fail = "foreign-create"
    result = call(s.copy, "activate")
    assert result["phase"] == "recovery"
    assert set(s.engine.rows) == {OLD, NEW}
    assert not any(method == "DELETE" for method, _ in s.engine.calls)
    assert (s.s / "secret-example.xml").read_text() == "private-or-database"


def test_rejects_another_apps_writable_parent(scenario):
    s = scenario
    s.engine.rows["e" * 64] = {
        "Id": "e" * 64,
        "Name": "/other",
        "Mounts": [{"Type": "bind", "Source": str(s.d.parent), "RW": True}],
    }
    assert call(s.copy)["phase"] == "failed"
    assert not s.d.exists()


def test_another_copy_uses_new_source_and_never_resets_previous_data(scenario):
    s = scenario
    prepared(s)
    assert call(s.copy, "activate")["phase"] == "complete"
    result = call(s.copy, extra={"storageId": "appdata", "folder": "third"})
    assert result["source"] == str(s.d)
    assert call(s.copy, "copy")["phase"] == "ready"
    assert call(s.copy, "activate")["phase"] == "complete"
    for root in (s.s, s.d, s.s.parent / (NAME + "-third")):
        assert (root / "secret-example.xml").read_text() == "private-or-database"
    assert len(s.engine.rows) == 1
