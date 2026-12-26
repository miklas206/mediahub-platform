import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient
from mediahub.apps.kometa import KometaCommand
from mediahub.errors import DomainError
from pydantic import ValidationError

from agent.kometa import Kometa, now
from agent.kometa_runner import IMAGE, OWNER, WORKER, Runner, documents
from agent.main import AgentConfig, create_agent, initialize

IDS = [1858, 8373, 38356, 91314, 335988, 424783, 667538]


def save(**changes):
    return KometaCommand(
        action="save",
        key="a" * 32,
        settings={
            "library": "1",
            "collections": [
                {"name": "Transformers", "rule": "transformers", "ids": IDS},
                {"name": "Julefilm", "rule": "christmas"},
                {"name": "Fredag", "rule": "friday", "home": False},
            ],
            **changes,
        },
    )


def service(tmp_path):
    control = SimpleNamespace(
        plex_connection=AsyncMock(return_value=("http://plex", "private-token")),
        inspect=AsyncMock(return_value={"Id": "f" * 64, "HostConfig": {"NetworkMode": "bridge"}}),
        plex_get=AsyncMock(
            side_effect=lambda _, url: ElementTree.fromstring(
                '<MediaContainer machineIdentifier="machine"/>'
                if url == "/identity"
                else '<MediaContainer><Directory key="1" uuid="movies" title="Film" type="movie"/><Directory key="2" title="TV" type="show"/></MediaContainer>'
            )
        ),
    )
    s = Kometa(
        SimpleNamespace(
            control=control,
            policy=AsyncMock(return_value=SimpleNamespace(installationId="plex-main")),
        ),
        tmp_path,
    )
    s.runner = SimpleNamespace(
        installed=AsyncMock(return_value=False),
        prepare=AsyncMock(),
        run=AsyncMock(),
        stop=AsyncMock(),
    )
    return s


def test_new_and_existing_plex_stay_unchanged_until_run(tmp_path):
    async def check():
        sentinel = tmp_path / "old-plex"
        sentinel.write_text("untouched")
        k = service(tmp_path)
        status = await k.status()
        assert status["libraries"] == [{"id": "1", "title": "Film"}]
        assert (
            not status["installed"]
            and not status["settings"]
            and not (tmp_path / "kometa").exists()
        )
        await k.command(save())
        assert b"a" * 32 not in (tmp_path / "kometa" / "plan.sealed").read_bytes()
        k = service(tmp_path)
        await k.tick(now())
        assert k.task is None
        await k.command(KometaCommand(action="run"))
        await k.task
        result = await k.status()
        assert result["last"]["state"] == "done"
        assert "private-token" not in json.dumps(result) and "a" * 32 not in json.dumps(result)
        _, cid, payload = k.runner.run.await_args.args
        assert payload["token"] == "private-token" and cid == "f" * 64
        assert "overlay_files" not in payload["config"]["libraries"]["Film"]
        rules = payload["collections"]["collections"]
        # Kometa requires the service for every Radarr field, even when false.
        assert not any(key.startswith("radarr_") for rule in rules.values() for key in rule)
        assert all(rule["collection_mode"] == "hide" for rule in rules.values())
        assert all(rule["visible_library"] == rule["visible_home"] for rule in rules.values())
        assert all(rule["visible_shared"] is False for rule in rules.values())
        assert rules["Transformers"]["visible_library"] is True
        assert rules["Transformers"]["collection_order"] == "release"
        assert rules["Transformers"]["tmdb_movie"] == IDS
        assert rules["Julefilm"]["visible_home"] == "range(12/01-12/31)"
        assert rules["Fredag"]["visible_home"] is False
        await k.command(KometaCommand(action="forget"))
        assert k.read() == {} and sentinel.read_text() == "untouched"

    asyncio.run(check())


def test_schedule_once_per_day_and_never_rebind_silently(tmp_path):
    async def check():
        k = service(tmp_path)
        current = now()
        await k.command(save(daily=True, hour=current.hour))
        await k.tick(current)
        await k.task
        await k.tick(current)
        assert k.runner.run.await_count == 1
        k.media.policy.return_value.installationId = "new-plex"
        await k.tick(current + timedelta(days=1))
        await k.task
        assert k.runner.run.await_count == 1
        assert (await k.status())["last"]["state"] == "error"
        with pytest.raises(DomainError):
            await k.command(save())

    asyncio.run(check())


def test_stop_blocks_parallel_changes_and_keeps_settings(tmp_path):
    async def check():
        k = service(tmp_path)

        async def hold(*args):
            await asyncio.Event().wait()

        k.runner.run = hold
        await k.command(save())
        await k.command(KometaCommand(action="run"))
        await asyncio.sleep(0)
        with pytest.raises(DomainError):
            await k.command(KometaCommand(action="forget"))
        await k.command(KometaCommand(action="stop"))
        assert k.read()["last"]["state"] == "stopped"
        k.runner.stop.assert_awaited_once_with(k.read()["owner"])

    asyncio.run(check())


def test_private_input_and_verified_poster_volume():
    async def check():
        owner = "c" * 32
        control = SimpleNamespace(
            docker=AsyncMock(return_value={"Driver": "local", "Labels": {OWNER: "foreign"}})
        )
        runner = Runner(control)
        runner.cli = AsyncMock(return_value=0)
        body = dict(
            documents(save(posters=True).settings, "Film"), key="private-key", token="private-token"
        )
        with pytest.raises(DomainError):
            await runner.run(owner, "a" * 64, body)
        assert runner.cli.await_count == 1
        control.docker.return_value["Labels"][OWNER] = owner
        await runner.run(owner, "a" * 64, body)
        args = runner.cli.await_args.args
        assert IMAGE in args and "private-key" not in str(args) and "private-token" not in str(args)
        assert runner.cli.await_args.kwargs["data"] == body
        compile(WORKER, "worker", "exec")

    asyncio.run(check())


@pytest.mark.parametrize(
    "data",
    [
        {"rule": "other", "name": "Unsafe"},
        {"rule": "new", "name": "../out"},
        {"rule": "custom", "name": "Film", "ids": [1, 1]},
        {"rule": "new", "name": "Film", "url": "https://external"},
    ],
)
def test_controlled_builders_only(data):
    with pytest.raises(ValidationError):
        save(collections=[data])


def test_authenticated_tls_and_redacted_errors(tmp_path):
    config = AgentConfig(state_dir=tmp_path, token_file=tmp_path / "token", _env_file=None)
    initialize(config)
    client = TestClient(create_agent(config), base_url="https://embedded.mediahub")
    url = "/v1/plex/kometa"
    assert client.get(url).status_code == 401
    client.headers["Authorization"] = "Bearer " + config.token_file.read_text().strip()
    assert client.get("http://embedded.mediahub" + url).status_code == 403
    reply = client.post(url, json={"action": "run", "key": "secret-text"})
    assert reply.status_code == 422 and "secret-text" not in reply.text


@pytest.mark.parametrize(("flag", "expected"), [("0", False), ("1", True), (None, None)])
def test_plex_pass_controls_row_guidance_without_blocking_collections(tmp_path, flag, expected):
    async def check():
        k = service(tmp_path)
        original = k.media.control.plex_get.side_effect

        def plex_get(policy, path):
            if path != "/":
                return original(policy, path)
            if flag is None:
                raise DomainError("plex_api_unavailable", "not available", 503)
            return ElementTree.Element("MediaContainer", myPlexSubscription=flag)

        k.media.control.plex_get.side_effect = plex_get
        status = await k.status()
        assert status["plexPass"] is expected
        assert status["issue"] is None
        assert status["libraries"] == [{"id": "1", "title": "Film"}]

    asyncio.run(check())
