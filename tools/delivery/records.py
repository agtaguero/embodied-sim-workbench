"""Immutable evidence and site-local, atomic release pointers."""

import fcntl
import os
import re
from contextlib import contextmanager
from pathlib import Path

from workbench.storage.capacity import digest, load, save


def pinned(tool):
    if not tool or not re.fullmatch(
        r"[a-z0-9][a-z0-9.:_/-]*/[a-z0-9._/-]+@sha256:[a-f0-9]{64}", tool
    ):
        raise ValueError("a pinned tool manifest is required")
    return tool


class Records:
    def __init__(self, path):
        self.root = Path(path)
        self.pointer = self.root / "active.json"

    def initialize(self, *, tool=None):
        if tool:
            pinned(tool)
        self.root.mkdir(mode=0o700)
        (self.root / "site.lock").touch(mode=0o600, exist_ok=False)
        state = dict(active=None, rollback=None, pending=None)
        if tool:
            state["tools"] = dict(current=tool, previous=None)
        save(self.pointer, state)

    @contextmanager
    def invocation(self):
        """Serialize triggers across build and qualification without blocking site snapshots."""
        fd = os.open(self.root / "delivery.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True

    @contextmanager
    def exclusive(self, *, reconcile=False, reclaim=False):
        fd = os.open(self.root / "site.lock", os.O_RDWR | os.O_NOFOLLOW)
        with os.fdopen(fd, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if reclaim:
                # A recovery copy retains its inputs beyond the snapshot lock.
                try:
                    (self.root / "recovery.json").lstat()
                except FileNotFoundError:
                    pass
                else:
                    raise RuntimeError("a recovery operation holds site resources")
            state = load(self.pointer)
            if state["pending"] and not reconcile:
                raise RuntimeError("reconcile the pending operation before proceeding")
            yield state

    def record(self, kind, body):
        if kind not in ("BuildResult", "Qualification", "Release"):
            raise ValueError("unknown record")
        value = {"schema": 1, "kind": kind, "body": body}
        key = digest(value)
        path = self.root / key
        if not path.exists():
            temp = self.root / (key + "." + str(os.getpid()))
            save(temp, value)
            try:
                os.link(temp, path)
                fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except FileExistsError:
                pass
            finally:
                temp.unlink()
        self.read(kind, key)
        return key

    def read(self, kind, key):
        if not re.fullmatch("[a-f0-9]{64}", key):
            raise ValueError("invalid reference")
        value = load(self.root / key)
        if value["schema"] != 1 or value["kind"] != kind or digest(value) != key:
            raise ValueError("unexpected record")
        return value["body"]


if __name__ == "__main__":
    import sys

    # The fixed bootstrap needs only read access to the pointer, not the site configuration.
    print(pinned(load(Records(sys.argv[1]).pointer)["tools"]["current"]))
