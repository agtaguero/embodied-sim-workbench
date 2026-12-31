"""Connections are short lived. A session lock serializes only the same upload/read/GC."""

from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

import psycopg
from psycopg.rows import dict_row


@dataclass(frozen=True)
class Database:
    dsn: str = field(repr=False)

    @contextmanager
    def session(self, project=None, version_id=None):
        with psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row) as db:
            if version_id is not None:
                # Session-scoped so slow object IO never holds a transaction open.
                db.execute(
                    "SELECT pg_advisory_lock(hashtextextended(%s,0))", (f"{project}/{version_id}",)
                )
            yield db

    @contextmanager
    def migration(self):
        """Keep preflight, schema changes and the first maintenance claim atomic."""
        with self.session() as db, db.transaction():
            db.execute("SELECT pg_advisory_xact_lock(581670)")
            yield db

    def initialize(self, *, closed=False):
        with self.migration() as db:
            self.apply_migrations(db, closed=closed)

    @staticmethod
    def apply_migrations(db, *, closed):
        """Called inside migration(), with the schema lock already held."""
        migrations = [
            Path(__file__).with_name(name).read_bytes()
            for name in (
                "001.sql",
                "002.sql",
                "003.sql",
                "004.sql",
                "005.sql",
                "006.sql",
                "007.sql",
                "008.sql",
                "009.sql",
                "010.sql",
            )
        ]
        expected = [
            {"version": i, "checksum": sha256(sql).hexdigest()}
            for i, sql in enumerate(migrations, 1)
        ]
        db.execute("""CREATE TABLE IF NOT EXISTS schema_version (
            version integer PRIMARY KEY, checksum text NOT NULL)""")
        applied = db.execute("SELECT * FROM schema_version ORDER BY version").fetchall()
        if applied != expected[: len(applied)]:
            raise RuntimeError("incompatible database schema")
        for i in range(len(applied), len(migrations)):
            db.execute(migrations[i].decode())
            db.execute(
                "INSERT INTO schema_version VALUES (%s,%s)", (i + 1, expected[i]["checksum"])
            )
        if closed:
            if not applied:
                db.execute("UPDATE admission SET mode='closed'")
            gate = db.execute("SELECT mode FROM admission FOR UPDATE").fetchone()
            if not gate or gate["mode"] != "closed":
                raise RuntimeError("drain and close the existing site before migration")
