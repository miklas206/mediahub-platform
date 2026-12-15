"""Copy one approved private app directory. Paths are pinned using directory descriptors."""

import hashlib
import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path

from mediahub.errors import DomainError

BLOCK = 1024 * 1024
MAX_ENTRIES = 500000
RESERVE = 64 * BLOCK


def reject(reason="The app folder changed. Inspect the original and make a new plan."):
    raise DomainError("app_copy_changed", reason, 409)


def signature(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_uid,
        info.st_gid,
        info.st_mode,
        info.st_nlink,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def identity(info):
    return f"{info.st_dev}:{info.st_ino}"


@contextmanager
def directory(path):
    if os.name != "posix" or not path.is_absolute() or ".." in path.parts or path == Path("/"):
        reject("Choose an approved app data folder on a Linux host.")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    # Ancestors may intentionally grant only traversal, for instance on a
    # private media mount. Ask for listing rights only on the chosen directory.
    transit = getattr(os, "O_PATH", os.O_RDONLY) | os.O_NOFOLLOW | os.O_DIRECTORY
    current = os.open("/", transit)
    try:
        for index, part in enumerate(path.parts[1:], start=1):
            child = os.open(
                part, flags if index == len(path.parts) - 1 else transit, dir_fd=current
            )
            os.close(current)
            current = child
        yield current
    finally:
        os.close(current)


def mount_id(fd):
    # st_dev alone cannot detect another bind of the same filesystem.
    # Linux supplies the mount ID of this already opened file descriptor.
    for field in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if field.startswith("mnt_id:"):
            return int(field.split()[1])
    reject("Approved storage is not verified mounted")


def private(fd, uid):
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        reject("Select a private directory owned by the installed app.")
    return info


def capacity(path):
    with directory(path) as d:
        disk = os.fstatvfs(d)
        return disk.f_bavail * disk.f_frsize


def target_status(destination, uid):
    with directory(destination.parent) as parent:
        parent_id = identity(os.fstat(parent))
        try:
            row = os.stat(destination.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return parent_id, None
        if not stat.S_ISDIR(row.st_mode):
            reject("The destination must be an empty app folder without links.")
        with directory(destination) as d:
            if mount_id(parent) != mount_id(d) or not os.path.samestat(private(d, uid), row):
                reject()
            if os.listdir(d):
                reject("The destination is not empty. Choose another folder.")
            return parent_id, identity(row)


def room(destination, required):
    free = capacity(destination.parent)
    if free < required:
        reject("There is not enough space for the copy and its safety margin.")
    return free


def _write(destination, data):
    while data:
        written = os.write(destination, data)
        if not written:
            raise OSError("short write")
        data = data[written:]


def _attributes(fd, info):
    # The agent is an unprivileged process. Never elevate set-ID bits or
    # broaden an owner-only directory using inherited default permissions.
    if os.fstat(fd).st_gid != info.st_gid:
        os.fchown(fd, -1, info.st_gid)
    os.fchmod(fd, stat.S_IMODE(info.st_mode) & 0o2777)
    os.utime(fd, ns=(info.st_atime_ns, info.st_mtime_ns))
    os.fsync(fd)


def measure(source, uid, cancelled, tick, *, destination=None, expected=None):
    """Stream a sorted manifest. No individual filename is returned to the browser."""
    state = {"files": 0, "bytes": 0, "directories": 0}
    manifest = hashlib.sha256()
    snapshot = hashlib.sha256()

    def check():
        if cancelled.is_set():
            raise DomainError(
                "app_copy_cancelled", "Copy cancelled. The original remains in use.", 409
            )

    def record(parts, info, digest):
        token = json.dumps(
            (
                parts,
                info.st_size if digest else 0,
                digest,
                info.st_mode & 0o2777,
                info.st_uid,
                info.st_gid,
            ),
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode()
        manifest.update(token + b"\n")
        snapshot.update(token + repr(signature(info)).encode() + b"\n")

    def walk(src, dst, parts, device):
        check()
        before = os.fstat(src)
        if before.st_dev != device or mount_id(src) != origin_mount or len(parts) > 64:
            reject("Copies cannot include nested mounts or deeply nested folders.")
        if before.st_uid != uid:
            reject("Every item must belong to the app account.")
        record(parts, before, None)
        for name in sorted(os.listdir(src)):
            check()
            if state["files"] + state["directories"] >= MAX_ENTRIES:
                reject("The folder is too large to inspect safely.")
            info = os.stat(name, dir_fd=src, follow_symlinks=False)
            if info.st_dev != device or info.st_uid != uid or stat.S_ISLNK(info.st_mode):
                reject("Linked, mounted or foreign items cannot be copied.")
            path = (*parts, name)
            if stat.S_ISDIR(info.st_mode):
                state["directories"] += 1
                child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=src)
                copy = None
                try:
                    if signature(os.fstat(child)) != signature(info):
                        reject()
                    if dst is not None:
                        os.mkdir(name, 0o700, dir_fd=dst)
                        copy = os.open(
                            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=dst
                        )
                    walk(child, copy, path, device)
                    if copy is not None:
                        _attributes(copy, info)
                finally:
                    os.close(child)
                    if copy is not None:
                        os.close(copy)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not info.st_mode & 0o6000:
                digest = hashlib.sha256()
                fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=src)
                out = None
                try:
                    if mount_id(fd) != origin_mount or signature(os.fstat(fd)) != signature(info):
                        reject()
                    if dst is not None:
                        out = os.open(
                            name,
                            os.O_WRONLY | os.O_NOFOLLOW | os.O_EXCL | os.O_CREAT,
                            0o600,
                            dir_fd=dst,
                        )
                    left = info.st_size
                    while left:
                        check()
                        block = os.read(fd, min(left, BLOCK))
                        if not block:
                            reject()
                        digest.update(block)
                        if out is not None:
                            _write(out, block)
                        state["bytes"] += len(block)
                        left -= len(block)
                        if expected and state["bytes"] > expected["bytes"]:
                            reject()
                        tick(state["bytes"], state["files"])
                    if signature(os.fstat(fd)) != signature(info):
                        reject()
                    if out is not None:
                        _attributes(out, info)
                    record(path, info, digest.hexdigest())
                    state["files"] += 1
                finally:
                    os.close(fd)
                    if out is not None:
                        os.close(out)
            else:
                reject("The folder contains a link, special file or unsafe permission.")
            if signature(os.stat(name, dir_fd=src, follow_symlinks=False)) != signature(info):
                reject()
        if signature(os.fstat(src)) != signature(before):
            reject()

    with directory(source) as root:
        first = private(root, uid)
        origin_mount = mount_id(root)
        with directory(source.parent) as container:
            if origin_mount != mount_id(container):
                reject("Copies cannot include nested mounts or deeply nested folders.")
        if destination is None:
            walk(root, None, (), first.st_dev)
        else:
            if (
                source == destination
                or source in destination.parents
                or destination in source.parents
                or not expected
                or identity(first) != expected["root"]
            ):
                reject()
            parent_id, existing = target_status(destination, uid)
            if [parent_id, existing] != expected["target"]:
                reject()
            room(destination, expected["requiredBytes"])
            check()
            with directory(destination.parent) as parent:
                if identity(os.fstat(parent)) != parent_id:
                    reject()
                if not existing:
                    os.mkdir(destination.name, 0o700, dir_fd=parent)
                    os.fsync(parent)
                with directory(destination) as dest:
                    if mount_id(dest) != mount_id(parent):
                        reject()
                    target = private(dest, uid)
                    if (
                        (existing and identity(target) != existing)
                        or os.listdir(dest)
                        or os.path.samestat(first, target)
                    ):
                        reject()
                    walk(root, dest, (), first.st_dev)
                    _attributes(dest, first)
                    if not os.path.samestat(target, destination.lstat()):
                        reject()
        if not os.path.samestat(first, source.lstat()):
            reject()
    check()
    state.update(sha256=manifest.hexdigest(), snapshot=snapshot.hexdigest(), root=identity(first))
    tick(state["bytes"], state["files"])
    return state
