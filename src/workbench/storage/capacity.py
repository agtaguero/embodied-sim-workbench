"""Short, process-safe filesystem reservations independent of application services."""

import fcntl
import json
import os
import stat
from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile


class Full(Exception):
    pass


class InsufficientHeadroom(Full):
    """A smaller, independently verified remaining peak may still fit."""


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return sha256(encode(value)).hexdigest()


def save(path, value):
    """Atomic replacement on the same volume, including directory durability."""
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(encode({"value": value, "sha256": digest(value)}))
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def load(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("missing or unsafe site record")
    envelope = json.loads(path.read_bytes())
    value = envelope["value"]
    if envelope["sha256"] != digest(value):
        raise ValueError("site record checksum mismatch")
    return value


def identity(path):
    path = Path(path)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or path.resolve() != path:
        raise ValueError("invalid volume path")
    return [info.st_dev, info.st_ino]


def natural(value):
    if type(value) is not int or value < 0:
        raise ValueError("invalid byte count")
    return value


class Capacity:
    def __init__(self, root, volumes):
        self.root = Path(root)
        self.volumes = volumes
        self.path = self.root / "reservations.json"

    def initialize(self):
        # Only for first installation. Never recreate a lost ledger on startup.
        if self.root.stat().st_mode & 0o077 or not self.volumes:
            raise ValueError("expected private site directory and volume map")
        for v in self.volumes.values():
            if identity(v["path"]) != v["identity"]:
                raise ValueError("wrong volume")
        (self.root / "capacity.lock").touch(mode=0o600, exist_ok=False)
        if self.path.exists():
            raise ValueError("existing ledger")
        save(
            self.path,
            {
                "schema": 1,
                "state": identity(self.root),
                "volumes": digest(self.volumes),
                "operations": {},
            },
        )

    @contextmanager
    def locked(self):
        fd = os.open(self.root / "capacity.lock", os.O_RDWR | os.O_NOFOLLOW)
        with os.fdopen(fd, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            ledger = load(self.path)
            if (
                ledger["schema"] != 1
                or ledger["state"] != identity(self.root)
                or ledger["volumes"] != digest(self.volumes)
                or not isinstance(ledger["operations"], dict)
            ):
                raise ValueError("site or volume configuration changed")
            yield ledger

    def reserve(self, operation, amounts, *, large=False, previous=None, exclusive=False):
        """Idempotent acquisition. Changes require the prior remaining peak (compare and swap)."""
        if not operation or not amounts or not any(natural(v) for v in amounts.values()):
            raise ValueError("empty reservation")
        with self.locked() as ledger:
            rows = ledger["operations"]
            new = {"remaining": amounts, "large": large}
            old = rows.get(operation)
            if exclusive and old:
                raise Full("active or unreconciled operation")
            if (
                old != new
                and (old or previous is not None)
                and old != {"remaining": previous, "large": large}
            ):
                raise ValueError("reservation changed")
            totals = Counter()
            floors = Counter()
            free = {}
            for key, v in self.volumes.items():
                path = Path(v["path"])
                if identity(path) != v["identity"]:
                    raise ValueError("wrong volume: " + key)
                device = v["identity"][0]
                fs = os.statvfs(path)
                # The dispatcher sees archive volumes read-only. Count every
                # reservation, but require write access only for this operation.
                if amounts.get(key) and fs.f_flag & os.ST_RDONLY:
                    raise Full("read-only destination: " + key)
                avail = fs.f_bavail * fs.f_frsize
                free[device] = min(avail, free.get(device, avail))
                floors[device] = max(
                    floors[device], *(natural(v[n]) for n in ("reserve", "eviction", "runtime"))
                )
            rows[operation] = new
            if large and sum(row["large"] for row in rows.values()) > 1:
                raise Full("another large operation is pending")
            for row in rows.values():
                for name, peak in row["remaining"].items():
                    totals[self.volumes[name]["identity"][0]] += natural(peak)
            if any(free[dev] < floors[dev] + amount for dev, amount in totals.items()):
                raise InsufficientHeadroom("insufficient headroom")
            if old != new:
                save(self.path, ledger)

    def release(self, operation, *, confirmed):
        if confirmed is not True:
            raise ValueError("verify retained files, writers and outstanding operations")
        with self.locked() as ledger:
            if ledger["operations"].pop(operation, None) is not None:
                save(self.path, ledger)


class DispatchBudget:
    def __init__(self, config):
        self.store = Capacity(config["root"], config["volumes"])
        self.peaks = config["peaks"]

    def reserve(self, attempt, lane, site, extra_output=0):
        amounts = self.peaks[lane].copy()
        if extra_output:
            amounts["output"] += natural(extra_output)
        if lane == "prepare" and amounts["cache"] < site.inputs.required_bytes():
            raise Full("input exceeds prepared peak")
        self.store.reserve("job-" + attempt, amounts)

    def release(self, attempt):
        self.store.release("job-" + attempt, confirmed=True)

    def recheck(self, attempt):
        self.store.reserve("job-" + attempt, self.peaks["device"])
