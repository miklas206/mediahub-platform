import os
import threading

import pytest
from mediahub.errors import DomainError

from agent import storage_tree as tree

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Linux storage controller")


@pytest.fixture
def folders(tmp_path):
    source = tmp_path / "app"
    source.mkdir(mode=0o700)
    (source / "cache").mkdir()
    (source / "Bibliotek").mkdir()
    (source / "Bibliotek" / "Ø og å").write_bytes(b"0123456789" * 360000)
    (source / "index").write_text("data")
    return source, tmp_path / "copy"


def transfer(pair, callback=lambda *_: None, cancel=None):
    original, destination = pair
    args = (os.geteuid(), cancel or threading.Event(), lambda *_: None)
    before = tree.measure(original, *args)
    expected = {
        **before,
        "target": list(tree.target_status(destination, args[0])),
        "requiredBytes": before["bytes"] + tree.RESERVE,
    }
    copied = tree.measure(
        original, args[0], args[1], callback, destination=destination, expected=expected
    )
    assert copied == before
    actual = tree.measure(destination, *args)
    assert actual["sha256"] == before["sha256"]
    assert before["sha256"] == tree.measure(original, *args)["sha256"]
    assert (destination / "index").stat().st_ino != (original / "index").stat().st_ino
    return actual


@pytest.mark.parametrize("existing", [False, True])
def test_copy_retains_data_and_metadata(folders, existing):
    source, dest = folders
    if existing:
        dest.mkdir(mode=0o700)
    source.chmod(0o2700)
    data = transfer(folders)
    assert data["files"] == 2 and data["bytes"] == 3600004
    assert (dest / "index").stat().st_mtime_ns == (source / "index").stat().st_mtime_ns
    assert (dest / "Bibliotek" / "Ø og å").read_bytes() == (
        source / "Bibliotek" / "Ø og å"
    ).read_bytes()


@pytest.mark.parametrize(
    "mode",
    [
        "file-link",
        "dir-link",
        "multi-link",
        "fifo",
        "dest-link",
        "nonempty",
        "foreign",
        "mode",
        "low-space",
        "owner",
        "external",
        "nested",
    ],
)
def test_unsafe_target_or_content_refused(folders, mode, tmp_path, monkeypatch):
    source, dest = folders
    other = tmp_path / "external"
    other.mkdir(mode=0o700)
    selected = source / "index"
    if mode == "dir-link":
        (source / "evil").symlink_to(other)
    if mode == "file-link":
        (source / "out").symlink_to(selected)
    if mode == "multi-link":
        os.link(selected, other / "link")
    if mode == "fifo":
        os.mkfifo(source / "pipe")
    if mode == "dest-link":
        dest.symlink_to(other)
    if mode == "nonempty":
        dest.mkdir(mode=0o700)
        (dest / ".keep").write_text("safe")
    if mode == "foreign":
        dest.mkdir(mode=0o755)
        dest.chmod(0o755)
    if mode == "mode":
        selected.chmod(0o4755)
    if mode == "low-space":
        monkeypatch.setattr(tree, "capacity", lambda _: 1)
    if mode == "owner":
        source.chmod(0o755)
    if mode == "external":
        (tmp_path / "link").symlink_to(other)
        dest = tmp_path / "link" / "folder"
    if mode == "nested":
        dest = source / "copy"
    with pytest.raises((DomainError, OSError)):
        transfer((source, dest))
    assert selected.read_text() == "data" and not (other / "index").exists()
    if mode == "nonempty":
        assert (dest / ".keep").read_text() == "safe"


def test_interrupted_stream_and_changed_source(folders):
    source, dest = folders
    cancel = threading.Event()
    with pytest.raises(DomainError, match="cancelled"):
        transfer(folders, lambda size, _: cancel.set(), cancel=cancel)
    assert (source / "Bibliotek" / "Ø og å").stat().st_size == 3600000
    assert (source / "index").read_text() == "data"
    assert (dest / "Bibliotek" / "Ø og å").stat().st_size < 3600000


def test_source_write_during_read_is_detected(folders):
    source, _ = folders

    def changed(*_):
        (source / "Bibliotek" / "Ø og å").write_bytes(b"app changed")

    with pytest.raises(DomainError, match="changed"):
        transfer(folders, changed)
    assert (source / "Bibliotek" / "Ø og å").read_bytes() == b"app changed"


@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="Linux search-only directory")
def test_traverse_without_listing_ancestors(tmp_path):
    parent = tmp_path / "traverse"
    leaf = parent / "data"
    leaf.mkdir(parents=True)
    parent.chmod(0o111)
    try:
        with tree.directory(leaf) as fd:
            assert os.path.samestat(os.fstat(fd), leaf.stat())
    finally:
        parent.chmod(0o700)


def test_same_device_nested_mount_is_rejected(folders, monkeypatch):
    s, _ = folders
    foreign = (s / "Bibliotek").stat()
    original = tree.mount_id
    monkeypatch.setattr(
        tree, "mount_id", lambda fd: -1 if os.path.samestat(foreign, os.fstat(fd)) else original(fd)
    )
    with pytest.raises(DomainError, match="nested mounts"):
        transfer(folders)
