"""Immutable evidence and site-local, atomic release pointers."""

import fcntl
import os
import re
from contextlib import contextmanager
from pathlib import Path

from workbench.storage.capacity import digest, load, save


class Records:
    def __init__(self, path):
        self.root = Path(path)
        self.pointer = self.root / "active.json"

    def initialize(self):
        self.root.mkdir(mode=0o700)
        (self.root / "site.lock").touch(mode=0o600, exist_ok=False)
        save(self.pointer, dict(active=None, rollback=None, pending=None))

    @contextmanager
    def exclusive(self, *, reconcile=False):
        with (self.root / "site.lock").open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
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
