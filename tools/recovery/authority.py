"""Bind source-side decisions to the site, database, volumes and reservation authority."""

from tools.recovery.media import Vault, checksum, directory, name
from workbench.storage.capacity import Capacity, digest, identity, load, save


class Source:
    def __init__(self, config, records, db):
        if "archive" in config:
            raise ValueError("imported media cannot authorize source changes")
        self.vault = Vault(config)
        self.records = records
        cap = config["capacity"]
        self.ledger = Capacity(cap["root"], cap["volumes"])
        with self.ledger.locked() as ledger:
            root = ledger["state"]
        self.fence = db.execute(
            "SELECT origin::text,operation,hold,issue,database_at FROM recovery_state"
        ).fetchone()
        if not self.fence or not self.fence["origin"] or self.fence["hold"] is not None:
            raise ValueError("source database unavailable or under maintenance")
        self.identity = dict(
            site=name(config["site"]),
            origin=self.fence["origin"],
            records=identity(directory(records.root, private=True)),
            ledger=root,
            media=self.vault.identities,
        )
        self.owner = {k: self.identity[k] for k in ("site", "origin", "records")}
        self.anchor = records.root / "recovery-origin.json"
        if (self.anchor.exists() or self.anchor.is_symlink()) and load(self.anchor) != self.owner:
            raise ValueError("different source database or site records")

    def idle(self, state):
        if self.fence["operation"] is not None or state.get("delivery"):
            raise RuntimeError("prior operation requires reconciliation")

    def check(self, index):
        authority = digest(self.identity)
        if (
            index["site"] != self.identity["site"]
            or index["media"] != self.identity["media"]
            or index["database"]["boundary"].get("origin") != self.identity["origin"]
            or index.get("authority", authority) != authority
        ):
            raise ValueError("archive belongs to a different source")

    def receipt(self, point, expected, *, publish=False):
        """A trusted digest off the archive lets audit attribute genuine media damage."""
        receipt = dict(source=self.identity, point=name(point), sha256=checksum(expected))
        if publish and not self.anchor.exists():
            save(self.anchor, self.owner)
        root = self.records.root / "recovery-points"
        if publish or root.exists() or root.is_symlink():
            path = directory(root, create=publish, private=True) / point
            if path.exists() or path.is_symlink():
                if load(path) != receipt:
                    raise ValueError("source or approved digest differs")
                return
            if publish:
                save(path, receipt)
                return
        # Completed points from before the local receipt must still have both
        # matching manifests and an explicit database origin. Never infer origin.
        index = self.vault.index(point, expected)
        if "authority" in index:
            raise ValueError("missing source receipt")
        self.check(index)
