"""An independently readable index on each physical medium and immutable, verified blobs."""

import fcntl
import os
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import TypeAdapter

from contracts import Id, Sha256
from contracts.artifacts import Member
from workbench.storage.capacity import Full, digest, identity, load, save
from workbench.storage.content import Mismatch, verify

SIDES = ("nvme", "hdd")
name = TypeAdapter(Id).validate_python
checksum = TypeAdapter(Sha256).validate_python


def sync(folder):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def directory(path, *, create=False, private=False):
    path = Path(path)
    if create and not path.exists() and not path.is_symlink():
        path.mkdir(mode=0o700)
        sync(path.parent)
    if not path.is_dir() or path.resolve() != path or (private and path.stat().st_mode & 0o077):
        raise ValueError("unsafe or non-private recovery directory")
    return path


@lru_cache
def physical(device):
    """Resolve ext4 partitions to their physical disk, including container bind mounts."""
    node = Path(f"/sys/dev/block/{os.major(device)}:{os.minor(device)}").resolve(strict=True)
    if (node / "partition").exists():
        node = node.parent
    if "virtual" in node.parts or not (node / "device").exists():
        raise ValueError("physical backing disk is not verifiable")
    return node


@contextmanager
def exclusive(records):
    """Serialize work on this vault even while the site is open for new writes."""
    fd = os.open(records.root / "recovery.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def files(index):
    for group in index["groups"]:
        for number, raw in enumerate(group["members"]):
            item = Member.model_validate(raw)
            if group.get("mode") == "evidence" and item.path.lower().endswith(".mp4"):
                continue
            yield group, number, item


def unique(index):
    known = {}
    for group, number, item in files(index):
        key = (group["backup"], item.sha256)
        if key in known:
            if known[key] != item.size:
                raise ValueError("inconsistent content length")
            continue
        known[key] = item.size
        yield group, number, item


def read(path, member, output=None):
    if path.resolve() != path or not path.is_file():
        raise Mismatch("missing or unsafe source")
    with path.open("rb") as stream:
        verify(stream, member, output)


def allocation(size, block):
    return size + (-size % block)


def atomic(path, writer):
    if path.is_symlink() or path.resolve() != path:
        raise ValueError("unsafe backup location")
    with NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            writer(out)
            out.flush()
            os.fsync(out.fileno())
            os.replace(temp, path)
            sync(path.parent)
        finally:
            temp.unlink(missing_ok=True)


class Vault:
    def __init__(self, config, *, survivor=None):
        self.sides = (survivor,) if survivor else SIDES
        self.roots = {}
        self.devices = {}
        self.identities = {}
        for label in self.sides:
            if label not in SIDES:
                raise ValueError("unknown medium")
            if "archive" in config:
                spec = config["archive"][label]
            else:
                spec = config["capacity"]["volumes"][config.get(label, label)]
            path = directory(spec["path"], private=True)
            self.roots[label] = path
            self.identities[label] = spec["identity"]
            if identity(path) != spec["identity"]:
                raise ValueError("wrong archive identity")
            disk = physical(path.stat().st_dev)
            if disk in self.devices:
                raise ValueError("archive directories share a physical disk")
            self.devices[disk] = label

    def opposite(self, path):
        try:
            label = self.devices[physical(path.stat().st_dev)]
        except KeyError as exc:
            raise ValueError("undeclared source disk") from exc
        return "hdd" if label == "nvme" else "nvme"

    def root(self, label):
        path = self.roots[label]
        if identity(path) != self.identities[label]:
            raise ValueError("volume changed during recovery")
        return path

    @contextmanager
    def lease(self, *, retire=False):
        """Targets use independent site locks. Serialize GC with readers of shared blobs."""
        with ExitStack() as stack:
            for side in self.sides:
                fd = os.open(self.root(side), os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
                stack.callback(os.close, fd)
                mode = fcntl.LOCK_EX if retire else fcntl.LOCK_SH
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
                if [os.fstat(fd).st_dev, os.fstat(fd).st_ino] != self.identities[side]:
                    raise ValueError("volume changed during recovery")
            yield self

    def active(self, point, expected):
        index = self.index(point, expected)
        for side in self.sides:
            tombstone = self.folder(side, point) / "retired.json"
            if tombstone.exists() or tombstone.is_symlink():
                raise ValueError("retired recovery point")
        return index

    def folder(self, label, point, *, create=False):
        parent = directory(self.root(label) / "points", create=create)
        path = parent / name(point)
        if create and (path.exists() or path.is_symlink()):
            raise ValueError("point name already in use")
        return directory(path, create=create)

    def blob(self, label, item, *, create=False, missing_ok=False):
        parent = self.root(label) / "blobs"
        shard = parent / item.sha256[:2]
        if missing_ok and not shard.exists():
            return None
        directory(parent, create=create)
        return directory(shard, create=create) / item.sha256

    def persist(self, index, key, *, before_write=None):
        expected = digest(index)
        missing = {}
        for side in self.sides:
            path = self.folder(side, index["point"]) / key
            if path.exists() or path.is_symlink():
                if load(path) != index:
                    raise ValueError("immutable point changed")
            else:
                missing[side] = path
        if before_write is not None:
            before_write(missing)
        for side, path in missing.items():
            if (
                self.folder(side, index["point"]) != path.parent
                or path.exists()
                or path.is_symlink()
            ):
                raise ValueError("point changed during write")
            save(path, index)
        self.index(index["point"], expected, key=key)
        return expected

    def index(self, point, expected, *, key="manifest.json"):
        checksum(expected)
        for label in self.sides:
            index = load(self.folder(label, point) / key)
            if (
                index.get("schema") != "recovery/1"
                or index.get("point") != point
                or digest(index) != expected
            ):
                raise ValueError("point identity or manifest mismatch")
        return index

    def check_dumps(self, index):
        if "hdd" in self.sides:
            root = self.folder("hdd", index["point"])
            for part in ("database", "git"):
                if info := index.get(part):
                    Member.model_validate(info["dump"]).verify(root)

    def check(self, index):
        self.check_dumps(index)
        totals = Counter()
        for group, _, member in unique(index):
            label = group["backup"]
            if label in self.sides:
                read(self.blob(label, member), member)
                totals[label] += member.size
            else:
                totals["missing"] += member.size
        return dict(totals)

    def transfers(self, index):
        """Measure before mkdir. Reuse only verified blobs, even on a resumed copy."""
        volumes = {side: os.statvfs(self.root(side)) for side in self.sides}
        # A new directory needs a block. Charge one extra block per new name
        # for directory growth. Keep one inode available for the final index.
        if any(fs.f_files and not fs.f_favail for fs in volumes.values()):
            raise Full("insufficient backup inodes")
        created = Counter()
        directories = set()
        for group, number, member in unique(index):
            label = group["backup"]
            path = self.blob(label, member, missing_ok=True)
            replacing = path is not None and path.exists()
            if replacing:
                try:
                    read(path, member)
                except Mismatch:
                    pass
                else:
                    yield group, number, member, None, False
                    continue
            fs = volumes[label]
            missing = 0
            if path is None:
                parent = self.root(label) / "blobs"
                for folder in (parent, parent / member.sha256[:2]):
                    if folder not in directories and not folder.exists():
                        directories.add(folder)
                        missing += 1
            # Serialize repairs so that each temporary inode is returned before
            # the next replacement. New files and directories stay allocated.
            extra = missing + int(not replacing)
            created[label] += extra
            if fs.f_files and created[label] + int(replacing) + 1 > fs.f_favail:
                raise Full("insufficient backup inodes")
            cost = allocation(member.size, fs.f_frsize) + extra * fs.f_frsize
            yield group, number, member, cost, replacing

    def needed(self, index):
        needed = dict.fromkeys(self.sides, 0)
        for group, _, _, cost, _ in self.transfers(index):
            if cost is not None:
                needed[group["backup"]] += cost
        return needed

    def copy(self, index, fetch, remaining):
        """Use only independently verified bytes. Repair through a fresh inode."""
        # Queue only immutable, file-backed inputs. Leave S3 requests serial.
        # The main thread owns deduplication, directory creation and the budget.
        limit = 16
        pending = deque()
        transfer = Counter()
        allocated = Counter()

        def finish():
            while pending:
                pending.popleft().result()

        with ThreadPoolExecutor(max_workers=limit) as pool:
            for group, number, member, cost, replacing in self.transfers(index):
                if cost is None:
                    transfer["reused"] += member.size
                    continue
                label = group["backup"]
                allocated[label] += cost
                if allocated[label] > remaining[label]:
                    raise Full("increase the approved backup peak")
                path = self.blob(label, member, create=True)
                transfer[label] += member.size

                def write(out, g=group, i=number, m=member):
                    fetch(g, i, m, out)

                if not replacing and group["type"] == "inputs" and member.size <= 8 * 1024**2:
                    if len(pending) == limit:
                        pending.popleft().result()
                    pending.append(pool.submit(atomic, path, write))
                else:
                    finish()
                    atomic(path, write)
            finish()
        return dict(transfer)
