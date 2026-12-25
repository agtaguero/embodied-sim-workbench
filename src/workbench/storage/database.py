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

    def initialize(self):
        schema = Path(__file__).with_name("001.sql").read_bytes()
        checksum = sha256(schema).hexdigest()
        with self.session() as db, db.transaction():
            db.execute("SELECT pg_advisory_xact_lock(581670)")
            db.execute("""CREATE TABLE IF NOT EXISTS schema_version (
                version integer PRIMARY KEY, checksum text NOT NULL)""")
            applied = db.execute("SELECT * FROM schema_version").fetchall()
            if not applied:
                db.execute(schema.decode())
                db.execute("INSERT INTO schema_version VALUES (1,%s)", (checksum,))
            elif applied != [{"version": 1, "checksum": checksum}]:
                raise RuntimeError("incompatible database schema")
