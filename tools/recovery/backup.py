"""The site lock fixes the boundary. A durable database pin protects the longer copy."""

import errno
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from tools.delivery.admission import references
from tools.delivery.records import Records
from tools.recovery import dependencies, postgres, sources
from tools.recovery.authority import Source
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


def pending(source, point):
    row = load(source.records.root / "recovery.json")
    if row.get("schema") != 2 or row.get("source") != source.identity or row["point"] != point:
        raise ValueError("different or unconfirmed recovery source")
    if row["phase"] != "retire" and not row.get("operation"):
        raise ValueError("missing backup operation")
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
        pending_images=index.get("pending_images"),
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
    records = Records(config["records"])
    marker = records.root / "recovery.json"
    operation = "backup-" + uuid4().hex
    status = dict(
        schema=2,
        phase="pinning",
        point=name(point),
        operation=operation,
        binding=sources.binding(config),
    )
    with (
        exclusive(records),
        records.exclusive(reclaim=True) as state,
        postgres.connect() as db,
        (source := Source(config, records, db)).vault.lease() as vault,
    ):
        source.idle(state)
        guard = config.get("snapshot_guard")
        if guard is not None:
            if scope != "daily" or guard != "wb_snapshot_guard":
                raise ValueError("invalid daily backup guard")
            postgres.check_guard(db, postgres.tables(db))
        status["source"] = source.identity
        if any((vault.root(side) / "points" / point).exists() for side in vault.sides):
            raise ValueError("point name already used")
        save(marker, status)
        postgres.pin(db, operation, config.get("max_age_seconds"))
        try:
            status["phase"] = "snapshot"
            save(marker, status)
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
                authority=digest(source.identity),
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
                db, folder, scope, operation, guarded=guard is not None
            )
            source.check(index)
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
    with (
        exclusive(records),
        postgres.connect() as db,
        (source := Source(config, records, db)).vault.lease() as vault,
    ):
        with records.exclusive():
            row = pending(source, point)
            if row["phase"] not in ("copy", "checked", "archived") or row[
                "binding"
            ] != sources.binding(config):
                raise ValueError("boundary incomplete or source changed")
        operation = row["operation"]
        fence = source.fence
        if fence["operation"] != operation and not (
            row["phase"] == "archived" and fence["operation"] is None
        ):
            raise RuntimeError("changed backup operation")
        index = None
        try:
            plan = vault.index(point, row["plan"], key="plan.json")
            source.check(plan)
            index = plan
            if fence["operation"] is None:
                if fence["database_at"] != datetime.fromisoformat(
                    index["database"]["boundary"]["at"]
                ):
                    raise ValueError("database receipt differs from archived point")
                source.receipt(point, row["sha256"])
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
            if row["phase"] == "archived" and digest(index) != row["sha256"]:
                raise ValueError("changed archived point")
            expected = vault.persist(index, "manifest.json")
        except Exception as error:
            if row["phase"] != "archived":
                postgres.notice(db, operation, issue(error), point=point, data=index)
            raise
        with records.exclusive():
            source.receipt(point, expected, publish=True)
            save(records.root / "recovery.json", dict(row, phase="archived", sha256=expected))
            if fence["operation"] == operation:
                postgres.notice(db, operation, None, point=point, data=index, success=True)
            source.ledger.release(operation, confirmed=True)
            cleanup(records)
        return report(index, expected)


def abandon(config, point):
    """Keep diagnostic files and original data. Only a failed operation can be abandoned."""
    records = Records(config["records"])
    with (
        exclusive(records),
        records.exclusive(),
        postgres.connect() as db,
        (source := Source(config, records, db)).vault.lease() as vault,
    ):
        row = pending(source, point)
        if row["phase"] not in ("pinning", "snapshot", "copy", "abandoning") or row[
            "binding"
        ] != sources.binding(config):
            raise ValueError("reconcile the verified operation or source change")
        operation = row["operation"]
        fence = source.fence
        if fence["operation"] is None and row["phase"] == "pinning":
            # Neither the reservation nor file creation can precede the database pin.
            cleanup(records)
            return dict(point=point, abandoned=True)
        if fence["operation"] != operation and not (
            row["phase"] == "abandoning"
            and fence["operation"] is None
            and fence["issue"] == "abandoned"
        ):
            raise RuntimeError("changed backup operation")
        folders = {}
        tombstone = dict(point=point, operation=operation)
        for side in vault.sides:
            path = vault.root(side) / "points" / name(point)
            if path.exists() or path.is_symlink():
                folder = folders[side] = vault.folder(side, point)
                manifest = folder / "manifest.json"
                abandoned = folder / "abandoned.json"
                if manifest.exists() or manifest.is_symlink():
                    raise ValueError("a completed archive exists")
                if (abandoned.exists() or abandoned.is_symlink()) and load(abandoned) != tombstone:
                    raise ValueError("different abandoned point")
        save(records.root / "recovery.json", dict(row, phase="abandoning"))
        if folders:
            for side in vault.sides:
                folder = folders.get(side) or vault.folder(side, point, create=True)
                save(folder / "abandoned.json", tombstone)
        if fence["operation"] == operation:
            postgres.notice(db, operation, "abandoned", point=point, success=True)
        source.ledger.release(operation, confirmed=True)
        cleanup(records)
        return dict(point=point, abandoned=True)


def verify(config, point, expected, *, survivor=None):
    with Vault(config, survivor=survivor).lease() as vault:
        return _verify(vault, point, expected, survivor)


def _verify(vault, point, expected, survivor=None):
    index = vault.active(point, expected)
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
    with (
        exclusive(records),
        postgres.connect() as db,
        (source := Source(config, records, db)).vault.lease() as vault,
    ):
        with records.exclusive(reclaim=True) as state:
            source.idle(state)
            source.receipt(point, expected)
            guarded = config.get("snapshot_guard") is not None
            if guarded:
                if config["snapshot_guard"] != "wb_snapshot_guard":
                    raise ValueError("invalid daily backup guard")
                postgres.check_guard(db, postgres.tables(db))
        try:
            return _verify(vault, point, expected)
        except Exception as error:
            code = issue(error)
            with records.exclusive(reclaim=True), db.transaction():
                if not db.execute(
                    """SELECT 1 FROM recovery_state WHERE origin::text=%s
                    AND operation IS NULL AND hold IS NULL FOR UPDATE""",
                    (source.identity["origin"],),
                ).fetchone():
                    raise ValueError("database changed during audit") from error
                db.execute(
                    "UPDATE protection_checks SET reason=%s,checked_at=clock_timestamp() WHERE point=%s",
                    (code, point),
                )
                db.execute("UPDATE recovery_state SET issue=%s", (code,))
                if guarded:
                    db.execute(
                        "SELECT public.wb_invalidate_point(%s::uuid, %s::text)",
                        (source.identity["origin"], point),
                    )
                else:
                    db.execute(
                        "UPDATE recovery_state SET verified_point=NULL WHERE verified_point=%s",
                        (point,),
                    )
            raise


def retire(config, point, expected):
    records = Records(config["records"])
    marker = records.root / "recovery.json"
    with (
        exclusive(records),
        records.exclusive() as state,
        postgres.connect() as db,
        (source := Source(config, records, db)).vault.lease(retire=True) as vault,
    ):
        source.idle(state)
        source.receipt(point, expected)
        obsolete = vault.index(point, expected)
        source.check(obsolete)
        retiring = dict(schema=1, phase="retire", point=point, sha256=expected)
        pending_retirement = dict(retiring, schema=2, source=source.identity)
        if (marker.exists() or marker.is_symlink()) and pending(
            source, point
        ) != pending_retirement:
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
        images.update(config.get("infrastructure_images", {}).values())
        for roles in references(db):
            images.update(roles.values())
        required = {image.split("@")[-1] for image in images}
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
            source.receipt(other, digest(current))
            source.check(current)
            if any((f / "retired.json").exists() for f in folders):
                retirement = dict(schema=1, phase="retire", point=other, sha256=digest(current))
                if any(load(f / "retired.json") != retirement for f in folders):
                    raise ValueError("unconfirmed retirement")
                continue
            vault.check(current)
            required.difference_update(
                g["image"].split("@")[-1] for g in current["groups"] if g["type"] == "image"
            )
            for group, _, item in unique(current):
                protected.add((group["backup"], item.sha256))
        if any(
            g["image"].split("@")[-1] in required
            for g in obsolete["groups"]
            if g["type"] == "image"
        ):
            raise ValueError("last archive of a referenced image")
        save(marker, pending_retirement)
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
