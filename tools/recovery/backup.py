"""The site lock fixes the boundary. A durable database pin protects the longer copy."""

import errno
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from tools.delivery.records import Records
from tools.recovery import dependencies, postgres, sources
from tools.recovery.media import Vault, exclusive, name, sync, unique
from workbench.storage.capacity import Capacity, Full, digest, encode, load, save
from workbench.storage.content import Mismatch


def now():
    return datetime.now(UTC).isoformat()


def issue(error):
    if isinstance(error, Full) or isinstance(error, OSError) and error.errno == errno.ENOSPC:
        return "capacity"
    return "mismatch" if isinstance(error, (ValueError, Mismatch, FileNotFoundError)) else "failed"


def reserve(config, operation, action, *, retry=False):
    cap = config["capacity"]
    ledger = Capacity(cap["root"], cap["volumes"])
    previous = None
    if retry:
        with ledger.locked() as data:
            previous = data["operations"][operation]["remaining"]
    ledger.reserve(operation, cap[action], previous=previous, large=True, exclusive=not retry)
    return ledger


def cleanup(records):
    (records.root / "recovery.json").unlink()
    sync(records.root)


def pending(records, point):
    row = load(records.root / "recovery.json")
    if row["schema"] != 1 or row["point"] != point:
        raise ValueError("different operation in progress")
    return row


def report(index, expected):
    return dict(
        point=index["point"],
        scope=index["scope"],
        sha256=expected,
        boundary=index["database"]["boundary"],
        transfer=index.get("transfer"),
        covered=len(index["business"]["coverage"]),
        git=index.get("git", {}).get("commit"),
        unarchived_images=index.get("unarchived_images", []),
    )


def budget(config, index):
    peaks = config["capacity"]["snapshot"]
    overhead = len(encode(index)) * 2 + 65536
    remaining = {label: peaks[config.get(label, label)] - overhead for label in ("nvme", "hdd")}
    remaining["hdd"] -= sum(
        index[key]["dump"]["size"] for key in ("database", "git") if key in index
    )
    if min(remaining.values()) < 0:
        raise Full("insufficient archive peak")
    return remaining


def snapshot(config, point, scope):
    if scope not in ("daily", "data", "site"):
        raise ValueError("invalid protection scope")
    if "archive" in config:
        raise ValueError("do not write to imported media")
    records = Records(config["records"])
    marker = records.root / "recovery.json"
    operation = "backup-" + uuid4().hex
    status = dict(
        schema=1,
        phase="snapshot",
        point=name(point),
        operation=operation,
        binding=sources.binding(config),
    )
    with exclusive(records), records.exclusive() as state, postgres.connect() as db:
        if marker.exists() or marker.is_symlink() or state.get("delivery"):
            raise RuntimeError("prior operation requires reconciliation")
        try:
            vault = Vault(config)
        except (OSError, ValueError) as error:
            postgres.notice(db, None, issue(error), point=point)
            raise
        if any((vault.root(side) / "points" / point).exists() for side in vault.sides):
            raise ValueError("point name already used")
        save(marker, status)
        postgres.pin(db, operation, config.get("max_age_seconds"))
        try:
            reserve(config, operation, "snapshot")
            volume = config["capacity"]["volumes"][config.get("database_volume", "nvme")]
            if vault.opposite(Path(volume["path"])) != "hdd":
                raise ValueError("database must be on the NVMe volume")
            for side in vault.sides:
                vault.folder(side, point, create=True)
            folder = vault.folder("hdd", point)
            index = dict(
                schema="recovery/1",
                site=name(config["site"]),
                point=point,
                scope=scope,
                media=vault.identities,
            )
            if config.get("repository"):
                index["git"] = dependencies.git_bundle(config, vault, folder)
            elif scope == "site":
                raise ValueError("missing source repository")
            required = set()
            if scope != "daily":
                index["state"] = state
                index["releases"], required = dependencies.declarations(records, state)
            storage = db.execute("SELECT pg_database_size(current_database()) AS bytes").fetchone()[
                "bytes"
            ]
            if storage > config["capacity"]["snapshot"][config.get("hdd", "hdd")]:
                raise Full("database larger than declared backup peak")
            index["database"], index["business"], snapshots = postgres.capture(
                db, folder, scope, operation
            )
            sources.bind(config, vault, index, snapshots, required)
            budget(config, index)
            plan = vault.persist(index, "plan.json")
            save(marker, dict(status, phase="copy", plan=plan))
        except Exception as error:
            postgres.notice(db, operation, issue(error), point=point)
            raise
        return dict(point=point, scope=scope, plan=plan, boundary=index["database"]["boundary"])


def copy(config, point):
    records = Records(config["records"])
    with exclusive(records), postgres.connect() as db:
        with records.exclusive():
            row = pending(records, point)
            if row["phase"] not in ("copy", "checked", "archived") or row[
                "binding"
            ] != sources.binding(config):
                raise ValueError("boundary incomplete or source changed")
        operation = row["operation"]
        index = None
        try:
            vault = Vault(config)
            index = vault.index(point, row["plan"], key="plan.json")
            if vault.identities != index["media"]:
                raise ValueError("archive identity changed")
            fence = db.execute("SELECT operation,origin::text FROM recovery_state").fetchone()
            if (
                fence["origin"] != index["database"]["boundary"]["origin"]
                or fence["operation"] != operation
                and row["phase"] != "archived"
            ):
                raise RuntimeError("changed backup identity")
            if row["phase"] == "copy":
                reserve(config, operation, "snapshot", retry=True)
                transferred = vault.copy(
                    index, sources.reader(config, vault), budget(config, index)
                )
                checked = vault.check(index)
                row.update(phase="checked", checked=checked, checked_at=now(), transfer=transferred)
                save(records.root / "recovery.json", row)
            else:
                vault.check(index)
            index.update(
                checked=row["checked"], checked_at=row["checked_at"], transfer=row["transfer"]
            )
            expected = vault.persist(index, "manifest.json")
        except Exception as error:
            if row["phase"] != "archived":
                postgres.notice(db, operation, issue(error), point=point, data=index)
            raise
        with records.exclusive():
            save(records.root / "recovery.json", dict(row, phase="archived", sha256=expected))
            if fence["operation"] == operation:
                postgres.notice(db, operation, None, point=point, data=index, success=True)
            cap = config["capacity"]
            Capacity(cap["root"], cap["volumes"]).release(operation, confirmed=True)
            cleanup(records)
        return report(index, expected)


def abandon(config, point):
    """Keep diagnostic files and original data. Only a failed operation can be abandoned."""
    records = Records(config["records"])
    with exclusive(records), records.exclusive(), postgres.connect() as db:
        row = pending(records, point)
        if row["phase"] not in ("snapshot", "copy"):
            raise ValueError("reconcile the verified operation")
        operation = row["operation"]
        vault = Vault(config)
        for side in vault.sides:
            path = vault.root(side) / "points" / name(point)
            if path.exists():
                folder = vault.folder(side, point)
                if (folder / "manifest.json").exists():
                    raise ValueError("a completed archive exists")
                save(folder / "abandoned.json", dict(point=point, operation=operation))
        fence = db.execute("SELECT operation FROM recovery_state").fetchone()
        if fence["operation"] is not None:
            postgres.notice(db, operation, "abandoned", point=point, success=True)
        cap = config["capacity"]
        Capacity(cap["root"], cap["volumes"]).release(operation, confirmed=True)
        cleanup(records)
        return dict(point=point, abandoned=True)


def verify(config, point, expected, *, survivor=None):
    vault = Vault(config, survivor=survivor)
    index = vault.index(point, expected)
    for side in vault.sides:
        if (vault.folder(side, point) / "retired.json").exists():
            raise ValueError("retired recovery point")
    versions = {
        (g["project"], g["version"]): g
        for g in index["groups"]
        if g["type"] in ("object", "catalog")
    }
    coverage = []
    for version in index["business"]["versions"]:
        project, ref = version["project"], version["id"]
        if version["state"] not in ("ready", "hidden"):
            continue
        group = versions.get((project, ref))
        if not group:
            mode = "not-copied"
        elif group["backup"] not in vault.sides:
            mode = "original-required"
        else:
            mode = group["mode"]
        coverage.append(dict(project=project, version=ref, sha256=version["sha256"], mode=mode))
    return dict(
        report(index, expected),
        versions=coverage,
        read=vault.check(index),
        survivor=survivor,
        database="hdd" in vault.sides,
        write_authority=False,
    )


def audit(config, point, expected):
    """Recheck the latest daily receipt; do not credit a newer or reselected version."""
    records = Records(config["records"])
    with exclusive(records), postgres.connect() as db:
        try:
            return verify(config, point, expected)
        except Exception as error:
            code = issue(error)
            with db.transaction():
                db.execute(
                    "UPDATE protection_checks SET reason=%s,checked_at=clock_timestamp() WHERE point=%s",
                    (code, point),
                )
                db.execute(
                    """UPDATE recovery_state SET issue=%s,verified_point=
                    CASE WHEN verified_point=%s THEN NULL ELSE verified_point END""",
                    (code, point),
                )
            raise


def retire(config, point, expected):
    records = Records(config["records"])
    marker = records.root / "recovery.json"
    with exclusive(records), records.exclusive() as state, postgres.connect() as db:
        vault = Vault(config)
        obsolete = vault.index(point, expected)
        if obsolete["site"] != config["site"] or obsolete["media"] != vault.identities:
            raise ValueError("retire only a local point")
        retiring = dict(schema=1, phase="retire", point=point, sha256=expected)
        if marker.exists() and pending(records, point) != retiring:
            raise RuntimeError("unfinished backup or cleanup")
        if db.execute(
            """SELECT 1 FROM recovery_state WHERE operation IS NOT NULL
           OR verified_point=%s OR database_at=%s UNION ALL
           SELECT 1 FROM protection_checks c JOIN versions v
           ON (c.project,c.version_id,c.epoch)=(v.project,v.id,v.protection_epoch)
           WHERE v.protected AND c.point=%s""",
            (point, obsolete["database"]["boundary"]["at"], point),
        ).fetchone():
            raise ValueError("point still referenced")
        protected = set()
        media = {
            tuple(sorted(p.name for p in (vault.root(side) / "points").iterdir()))
            for side in vault.sides
        }
        if len(media) != 1:
            raise ValueError("incomplete vault inventory")
        _, images = dependencies.declarations(records, state)
        for other in media.pop():
            if other == point:
                continue
            folders = [vault.folder(s, other) for s in vault.sides]
            if (folders[0] / "abandoned.json").exists():
                abandoned = load(folders[0] / "abandoned.json")
                if (
                    abandoned["point"] != other
                    or not abandoned["operation"]
                    or any(
                        (f / "manifest.json").exists() or load(f / "abandoned.json") != abandoned
                        for f in folders
                    )
                ):
                    raise ValueError("unconfirmed abandoned backup")
                continue
            current = load(folders[0] / "manifest.json")
            vault.index(other, digest(current))
            if any((f / "retired.json").exists() for f in folders):
                retirement = dict(schema=1, phase="retire", point=other, sha256=digest(current))
                if any(load(f / "retired.json") != retirement for f in folders):
                    raise ValueError("unconfirmed retirement")
                continue
            vault.check(current)
            images.difference_update(g["image"] for g in current["groups"] if g["type"] == "image")
            for group, _, item in unique(current):
                protected.add((group["backup"], item.sha256))
        if any(g.get("image") in images for g in obsolete["groups"]):
            raise ValueError("last archive of active or rollback image")
        save(marker, retiring)
        for side in vault.sides:
            save(vault.folder(side, point) / "retired.json", retiring)
        for group, _, item in unique(obsolete):
            key = group["backup"], item.sha256
            if key not in protected:
                path = vault.blob(key[0], item)
                path.unlink(missing_ok=True)
                sync(path.parent)
        folder = vault.folder("hdd", point)
        for path in (folder / "database.dump", folder / "source.bundle"):
            path.unlink(missing_ok=True)
        sync(folder)
        cleanup(records)
        return dict(point=point, retired=True)
