import os
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from workbench.storage.capacity import Capacity, Full, identity, load


def test_dispatch_counts_read_only_archives_without_write_access(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    volumes = {}
    for name in ("cache", "archive"):
        path = tmp_path / name
        path.mkdir()
        volumes[name] = dict(
            path=str(path), identity=identity(path), reserve=10, runtime=0, eviction=0
        )
    store = Capacity(tmp_path, volumes)
    store.initialize()
    readonly = set()
    monkeypatch.setattr(
        os,
        "statvfs",
        lambda path: SimpleNamespace(
            f_flag=os.ST_RDONLY if str(path) in readonly else 0, f_frsize=1, f_bavail=100
        ),
    )
    store.reserve("snapshot", {"archive": 60})
    readonly.add(volumes["archive"]["path"])
    store.reserve("prepare", {"cache": 30})
    with pytest.raises(Full, match="insufficient"):
        store.reserve("new", {"cache": 1})
    with pytest.raises(Full, match="read-only"):
        store.reserve("another", {"archive": 1})
    assert set(load(store.path)["operations"]) == {"prepare", "snapshot"}


def test_one_filesystem_serializes_reservations_and_survives_restart(tmp_path, monkeypatch):
    state = tmp_path / "site"
    state.mkdir(mode=0o700)
    volumes = {}
    for key in ("cache", "registry"):
        path = tmp_path / key
        path.mkdir()
        volumes[key] = dict(
            path=str(path), identity=identity(path), reserve=10, runtime=15, eviction=20
        )
    store = Capacity(state, volumes)
    store.initialize()
    monkeypatch.setattr("os.statvfs", lambda p: SimpleNamespace(f_flag=0, f_frsize=1, f_bavail=100))
    with pytest.raises(Full):
        store.reserve("batch", {"cache": 41, "registry": 40})

    def attempt(i):
        try:
            store.reserve(str(i), {"cache": 41})
            return str(i)
        except Full:
            return None

    with ThreadPoolExecutor(6) as pool:
        winners = [w for w in pool.map(attempt, range(6)) if w]
    assert len(winners) == 1
    op = winners[0]
    store = Capacity(state, volumes)
    store.reserve(op, {"cache": 41})
    with pytest.raises(Full, match="unreconciled"):
        store.reserve(op, {"cache": 41}, exclusive=True)
    with pytest.raises(ValueError):
        store.release(op, confirmed=False)
    with pytest.raises(ValueError):
        store.reserve(op, {"cache": 1})
    store.reserve(op, {"cache": 30}, previous={"cache": 41})
    store.reserve("restore", {"registry": 50}, large=True)
    with pytest.raises(Full):
        store.reserve("backup", {"registry": 1}, large=True)
    store.release(op, confirmed=True)
    assert list(load(store.path)["operations"]) == ["restore"]
    (tmp_path / "cache").rename(tmp_path / "missing")
    with pytest.raises(FileNotFoundError):
        store.reserve("prepare", {"cache": 2})
    (tmp_path / "cache").mkdir()
    with pytest.raises(ValueError, match="wrong volume"):
        store.reserve("prepare", {"cache": 2})
    (tmp_path / "cache").rename(tmp_path / "wrong")
    (tmp_path / "missing").rename(tmp_path / "cache")
    store.path.write_text('{"value":{},"sha256":"bad"}')
    with pytest.raises(ValueError, match="checksum"):
        store.reserve("prepare", {"cache": 2})
    store.path.unlink()
    with pytest.raises(ValueError, match="missing"):
        store.reserve("prepare", {"cache": 2})
    with pytest.raises(FileExistsError):
        store.initialize()


def test_dataset_scratch_is_reserved_on_top_of_fixed_cpu_peak(tmp_path, monkeypatch):
    from workbench.storage.capacity import DispatchBudget

    tmp_path.chmod(0o700)
    budget = DispatchBudget(
        dict(
            root=tmp_path,
            volumes=dict(
                output=dict(
                    path=str(tmp_path),
                    identity=identity(tmp_path),
                    reserve=10,
                    runtime=0,
                    eviction=0,
                )
            ),
            peaks={"cpu": {"output": 20}},
        )
    )
    budget.store.initialize()
    monkeypatch.setattr("os.statvfs", lambda p: SimpleNamespace(f_flag=0, f_frsize=1, f_bavail=100))
    with pytest.raises(Full):
        budget.reserve("too-big", "cpu", None, 71)
    budget.reserve("delivery", "cpu", None, 70)
    with pytest.raises(Full):
        budget.reserve("another", "cpu", None)
    budget.release("delivery")
    assert budget.peaks == {"cpu": {"output": 20}}
