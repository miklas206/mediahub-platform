import json
import os
import time

import pytest
from mediahub.contracts import Health
from mediahub.platform_update_runtime import MaintenanceReview

import scripts.platform_update_host as host


def test_recheck_only_selected_app(logged_in, monkeypatch):
    svc = logged_in.app.state.services
    rows = svc.apps.list()
    assert rows
    checked = []

    async def health(app_id):
        checked.append(app_id)
        return Health(status="degraded", summary="single test")

    monkeypatch.setattr(svc.apps, "health", health)
    target = rows[0]["id"]
    result = logged_in.get("/api/v1/apps", params={"only": target})
    assert result.status_code == 200
    assert [app["id"] for app in result.json()["data"]] == [target]
    assert logged_in.get("/api/v1/apps?only=unknown").json()["data"] == []
    assert checked == [target]


def test_admin_must_approve_exact_preview(logged_in, monkeypatch):
    api = "/api/v1/maintenance/cleanup"
    body = dict(revision="1" * 64, checkedAt=int(time.time()), confirm=True)
    assert logged_in.post(api, json={**body, "confirm": False}).status_code == 409
    assert logged_in.post(api, json={**body, "image": "untrusted"}).status_code == 422
    calls = []

    def record(*args):
        calls.append(args)
        return {"state": "queued"}

    monkeypatch.setattr(logged_in.app.state.services.platform_update, "start_maintenance", record)
    assert logged_in.post(api, json=body).status_code == 202 and calls == [
        (body["revision"], body["checkedAt"])
    ]


@pytest.fixture
def lab(tmp_path, monkeypatch):
    u = host.HostUpdater(tmp_path)
    ledgers = tmp_path / "local-apps"
    ledgers.mkdir()
    folder = u.updates / "staging" / ("a" * 32)
    folder.mkdir(parents=True)
    archive = folder / "mediahub-source.tar.gz"
    archive.write_bytes(b"content")
    media = folder / "user.mp4"
    media.write_bytes(b"video")
    (folder / "mediahub-agent-image.tar.gz").symlink_to(media)
    for path in (archive, folder):
        os.utime(path, (1, 1))
    apt = tmp_path / "apt"
    apt.mkdir()
    (apt / "test.deb").write_bytes(b"cache")
    (apt / "partial").mkdir()
    (apt / "partial/package.deb").write_bytes(b"partial")
    monkeypatch.setattr(host, "APT_ARCHIVES", apt)
    monkeypatch.setattr(u, "_directory", lambda path, **kwargs: path)
    monkeypatch.setattr(
        u, "_atomic_json", lambda path, value, **kwargs: path.write_text(json.dumps(value))
    )
    images = []
    for n in range(1, 9):
        key = ("%x" % n) * 64
        images.append(
            {
                "Id": "sha256:" + key,
                "RepoTags": ["mediahub-web-gateway:" + key[:16]],
                "Config": {
                    "Labels": {
                        "org.mediahub.gateway.source": key,
                        "org.mediahub.managed-component": "vpn-gateway",
                    }
                },
            }
        )
    images[6]["Config"]["Labels"] = {}
    images[7]["RepoTags"].append("user:tag")
    ids = [row["Id"] for row in images]
    u.compose.write_text(json.dumps({"services": {"core": {"image": "app"}}}))
    rollback = u.backups / ("c" * 32)
    rollback.mkdir(parents=True)
    (rollback / "compose.json").write_text(json.dumps({"services": {}}))
    (rollback / "vpn-helper-images.json").write_text(json.dumps({"images": {"helper": ids[3]}}))
    (ledgers / "vpn-helper-images.json").write_text(
        json.dumps({"images": {"now": ids[0]}, "previousImages": [ids[1]]})
    )
    containers = {"b" * 12: (ids[2], "exited"), "f" * 12: (ids[4], "running")}
    removed = []

    def simulate(*args):
        if args[:3] == ("docker", "image", "ls"):
            return "\n".join(
                json.dumps({"Repository": "mediahub-web-gateway", "ID": row["Id"]})
                for row in images
            )
        if args[:4] == ("docker", "image", "inspect", "--format"):
            return ids[0]
        if args[:3] == ("docker", "image", "inspect"):
            return json.dumps([images[ids.index(args[-1])]])
        if args == ("docker", "ps", "-aq"):
            return "\n".join(containers)
        if args[:4] == ("docker", "inspect", "--type", "container"):
            return "\n".join(" ".join((key + "d" * 52, *containers[key])) for key in args[6:])
        if args[:4] == ("docker", "image", "rm", "--no-prune"):
            removed.append(args[4])
            return ""
        pytest.fail(str(args))

    monkeypatch.setattr(u, "command", simulate)

    def run(action="maintenance-preview", approval=None):
        req = {"action": action, "operationId": "3" * 32}
        if approval:
            req.update(revision=approval["revision"], checkedAt=approval["checkedAt"])
        (u.updates / "request.json").write_text(json.dumps(req))
        u._maintenance(req)
        return json.loads((u.updates / "maintenance-status.json").read_text())

    return u, ids, containers, removed, archive, media, apt, run


def test_preview_is_read_only_and_preserves_every_reference(lab):
    u, ids, containers, removed, archive, media, apt, run = lab
    reviewed = run()["review"]
    assert MaintenanceReview.model_validate(reviewed).model_dump() == reviewed
    assert len(reviewed["images"]) == 6 and reviewed["cacheBytes"] == 12
    refs = {v["id"]: v["references"] for v in reviewed["images"]}
    assert refs == {
        ids[0]: ["compose", "current"],
        ids[1]: ["previous"],
        ids[2]: ["stopped:" + "b" * 12],
        ids[3]: ["rollback:" + "c" * 32],
        ids[4]: ["running:" + "f" * 12],
        ids[5]: [],
    }
    assert (
        archive.read_bytes() == b"content"
        and (apt / "test.deb").exists()
        and not (apt / "lock").exists()
    )
    assert not removed
    status = run("maintenance", reviewed)
    assert status["state"] == "succeeded"
    assert removed == [ids[5]] == status["helperCleanup"]["removedImageIds"]
    assert not archive.exists() and not (apt / "test.deb").exists()
    assert (apt / "partial/package.deb").read_bytes() == b"partial"
    assert (
        media.read_bytes() == b"video"
        and (archive.parent / "mediahub-agent-image.tar.gz").is_symlink()
    )


@pytest.mark.parametrize(
    "reason", ["reference", "stale", "replacement", "no_approval", "no_ledger", "changed_tag"]
)
def test_failed_review_never_starts_cleanup(lab, reason, monkeypatch):
    u, ids, containers, removed, archive, media, apt, run = lab
    approved = run()["review"]
    if reason == "reference":
        containers["1" * 12] = (ids[5], "created")
    elif reason == "stale":
        approved["checkedAt"] -= 601
    elif reason == "no_approval":
        approved = None
    elif reason == "no_ledger":
        (u.root / "local-apps/vpn-helper-images.json").unlink()
    elif reason == "changed_tag":
        previous = u.command

        def renamed(*args):
            result = previous(*args)
            if args[:3] == ("docker", "image", "inspect") and args[-1] == ids[5]:
                return result.replace("mediahub-web-gateway:", "foreign:")
            return result

        monkeypatch.setattr(u, "command", renamed)
    else:
        archive.write_bytes(b"other")
        os.utime(archive, (1, 1))
    assert run("maintenance", approved)["state"] == "failed"
    assert not removed and archive.exists() and (apt / "test.deb").exists() and media.exists()


def test_candidate_rechecked_at_removal(lab):
    u, ids, containers, removed, archive, media, apt, run = lab
    plan = u._maintenance_plan(int(time.time()))
    containers["e" * 12] = (ids[5], "running")
    with pytest.raises(ValueError, match="Image use changed"):
        u._apply_maintenance(plan, {})
    assert removed == [] and media.exists()


def test_selected_storage_recheck_visits_one_registered_folder(logged_in, monkeypatch):
    from mediahub.db import StorageLocation

    svc = logged_in.app.state.services
    with svc.sessions() as db:
        target = StorageLocation(name="Archive A", kind="movies", path="/tmp/archive-a")
        other = StorageLocation(name="Archive B", kind="movies", path="/tmp/archive-b")
        db.add_all([target, other])
        db.flush()
        identifier = target.id
        db.commit()
    requests = []

    async def inspect(method, path, body):
        requests.append((method, path, body))
        return {"exists": True, "readable": True, "writable": False}

    monkeypatch.setattr(svc.agent, "request", inspect)
    result = logged_in.get("/api/v1/storage/locations", params={"only": identifier})
    assert result.status_code == 200
    assert [r["name"] for r in result.json()["data"]] == ["Archive A"]
    assert logged_in.get("/api/v1/storage/locations?only=unknown").json()["data"] == []
    assert requests == [("POST", "/v1/directories/inspect", {"path": "/tmp/archive-a"})]
