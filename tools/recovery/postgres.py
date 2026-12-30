"""Pin a small control database, export a consistent dump, and compare an empty rebuild."""

import os
import subprocess
from collections import defaultdict
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.types.json import Jsonb

from contracts.api import CreateRun, Manifest
from contracts.api.evaluation import Choice, Selection
from contracts.api.trial import Trial
from contracts.artifacts import Batch, Member
from workbench.execution.runs import inputs as run_inputs
from workbench.storage.database import Database

# Never restore active authorizations or assert that a copy is still protected.
FENCES = ("admission", "instances", "recovery_state", "protection_checks")


def connect():
    return Database(os.environ["PG_DSN"]).session()


def client(db, command, *args):
    """Use psycopg's peer without putting credentials in argv or logs."""
    params = conninfo_to_dict(os.environ["PG_DSN"])
    names = {"dbname": "database", "connect_timeout": "connect_timeout"}
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    for key, value in params.items():
        if key not in {
            "host",
            "port",
            "dbname",
            "user",
            "password",
            "passfile",
            "sslmode",
            "sslrootcert",
            "sslcert",
            "sslkey",
            "connect_timeout",
        }:
            raise ValueError("unsupported database connection option")
        env["PG" + names.get(key, key).upper()] = value
    if not {"dbname", "user", "host"}.issubset(params):
        raise ValueError("explicit database, user and host required")
    # libpq can select an address or port via the environment, DNS or a host list.
    # Pin the child to the peer whose snapshot or empty target we just checked.
    info = db.info
    env.update(PGHOST=info.host, PGPORT=str(info.port), PGUSER=info.user, PGDATABASE=info.dbname)
    if info.hostaddr:
        env["PGHOSTADDR"] = info.hostaddr
    if "--list" not in args:
        args = ("--dbname", make_conninfo(dbname=info.dbname), *args)
    subprocess.run(
        [command, "--no-password", *args], check=True, env=env, stdout=subprocess.DEVNULL
    )


def grants(db):
    """Password-free declarations for the site's dedicated PostgreSQL cluster."""
    return {
        "version": db.info.server_version,
        "database": db.execute("""SELECT pg_get_userbyid(datdba) AS owner,datacl::text AS acl,
            pg_encoding_to_char(encoding) AS encoding,datcollate,datctype,t.spcname
            FROM pg_database d JOIN pg_tablespace t ON d.dattablespace=t.oid
            WHERE datname=current_database()""").fetchone(),
        "roles": db.execute("""SELECT rolname,rolsuper,rolinherit,rolcreaterole,rolcreatedb,
            rolcanlogin,rolreplication,rolconnlimit,rolbypassrls,rolvaliduntil::text
            FROM pg_roles WHERE rolname !~ '^pg_' ORDER BY rolname""").fetchall(),
        "memberships": db.execute("""SELECT pg_get_userbyid(roleid) AS role,
            pg_get_userbyid(member) AS subject,pg_get_userbyid(grantor) AS grantor,
            admin_option,inherit_option,set_option FROM pg_auth_members
            WHERE pg_get_userbyid(member) !~ '^pg_' ORDER BY role,subject,grantor""").fetchall(),
        "tablespaces": db.execute("""SELECT spcname,pg_get_userbyid(spcowner) AS owner,
            spcacl::text AS acl FROM pg_tablespace WHERE spcname !~ '^pg_' ORDER BY spcname""").fetchall(),
    }


def tables(db):
    return [
        r["tablename"]
        for r in db.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename"
        )
    ]


def compare_set(db):
    """An order-independent count + digest per table, preserving public ACL and identity state."""
    db.execute("SET TIME ZONE 'UTC'")
    result = {}
    for name in tables(db):
        if name in FENCES:
            continue
        query = sql.SQL(
            'SELECT value FROM (SELECT to_jsonb(t)::text AS value FROM {} t) s ORDER BY value COLLATE "C"'
        )
        checksum = sha256()
        count = 0
        # A dispatch row can carry a complete multi-installation template. Stream
        # rows in the original order to preserve compatibility without buffering
        # a copy of every template for a large evaluation matrix.
        with db.cursor() as cursor:
            for row in cursor.stream(query.format(sql.Identifier("public", name))):
                checksum.update(row["value"].encode() + b"\n")
                count += 1
        result[name] = {"rows": count, "sha256": checksum.hexdigest()}
    sequences = {}
    for row in db.execute("SELECT sequencename FROM pg_sequences WHERE schemaname='public'"):
        name = row["sequencename"]
        sequences[name] = db.execute(
            sql.SQL("SELECT last_value,is_called FROM {}").format(sql.Identifier("public", name))
        ).fetchone()
    acl = db.execute("""SELECT relname,relkind::text,pg_get_userbyid(relowner) AS owner,
        relacl::text AS acl,(SELECT spcname FROM pg_tablespace WHERE oid=reltablespace) AS tablespace
        FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind IN ('r','S','v','m')
        ORDER BY relname""").fetchall()
    return dict(tables=result, sequences=sequences, acl=acl)


def closure(business, selected):
    """Expand immutable sources, including retained trajectory prefixes, without changing user intent."""
    required = {}
    for link in business.get("asset_dependencies", ()):
        required.setdefault((link["project"], link["version_id"]), set()).add(link["dependency"])
    inputs = {}
    for item in business["run_inputs"]:
        inputs.setdefault((item["project"], item["run_id"]), set()).add(item["version_id"])
    retained = {
        (v["project"], v["id"]) for v in business["versions"] if v["state"] in ("ready", "hidden")
    }
    previous = {}
    for batch in sorted(business["batches"], key=lambda b: b["batch_index"]):
        project = batch["project"]
        key = project, batch["version_id"]
        if key not in retained:
            continue
        job = project, batch["run_id"]
        links = required.setdefault(key, set())
        links.update(inputs.get(job, ()))
        if job in previous:
            links.add(previous[job])
        previous[job] = key[1]
    result = dict(selected)
    stack = [k for k, value in result.items() if value == "full"]
    while stack:
        key = stack.pop()
        for name in required.get(key, ()):
            parent = (key[0], name)
            if result.get(parent) != "full":
                result[parent] = "full"
                stack.append(parent)
    return result


def check_history(jobs, versions, business):
    """Keep the submitted matrix and run inputs distinct from the current installation."""
    datasets = {(r["project"], r["run_id"]) for r in business["dataset_jobs"]}
    inputs = defaultdict(set)
    for item in business["run_inputs"]:
        inputs[item["project"], item["run_id"]].add(item["version_id"])
    evaluations = {}
    for key, row in jobs.items():
        request = CreateRun.model_validate_json(row["request"])
        if request.config.digest() != row["config_sha256"]:
            raise ValueError("inconsistent run binding")
        required = set(run_inputs(request, key in datasets))
        if inputs[key] != {ref.version_id for ref, _ in required}:
            raise ValueError("inconsistent run input set")
        for ref, kind in required:
            version = versions[key[0], ref.version_id]
            if version["kind"] != kind or version["sha256"] != ref.sha256:
                raise ValueError("inconsistent run input version")
        if request.config.evaluation:
            evaluations[key] = request.config

    links = defaultdict(list)
    for item in business.get("evaluation_runs", ()):
        links[item["project"], item["request_key"]].append(item)
    for row in business.get("evaluation_sets", ()):
        # A restored queue can now use another namespace or repository. Preserve
        # the submitted profile digests while checking the immutable case order.
        selection = Selection.model_validate_json(row["selection"])
        linked = links.pop((row["project"], row["request_key"]), ())
        cases = []
        profiles = set()
        seen = set()
        for ordinal, item in enumerate(sorted(linked, key=lambda r: r["ordinal"])):
            key = row["project"], item["run_id"]
            config = evaluations.pop(key, None)
            if (
                not config
                or item["ordinal"] != ordinal
                or jobs[key]["created_by"] != row["subject"]
                or config.evaluation.benchmark != selection.benchmark
            ):
                raise ValueError("inconsistent evaluation run")
            plan = config.evaluation
            scene = plan.scenario
            choice = Choice(
                group=scene.group,
                task=scene.task,
                seed=scene.seed,
                count=len(config.work),
                retain=plan.retain,
            )
            profile = config.protocol.sha256, config.policy.weights.sha256
            if (choice, profile) in seen:
                raise ValueError("duplicate evaluation run")
            seen.add((choice, profile))
            if not cases or cases[-1] != choice:
                cases.append(choice)
            profiles.add(profile)
        if tuple(cases) != selection.cases or len(profiles) != len(selection.profiles):
            raise ValueError("inconsistent evaluation selection")
    if evaluations or links:
        raise ValueError("unlinked evaluation history")


def inventory(db, scope):
    """Keep enough ownership, lineage and deletion state to audit a surviving copy."""

    def rows(name):
        return [
            r["payload"]
            for r in db.execute(
                sql.SQL(
                    "SELECT to_jsonb(t) AS payload FROM {} t ORDER BY to_jsonb(t)::text"
                ).format(sql.Identifier("public", name))
            )
        ]

    versions = rows("versions")
    available_tables = set(tables(db))
    provenance = {
        table: rows(table)
        for table in (
            "asset_notes",
            "asset_dependencies",
            "asset_checks",
            "evaluation_sets",
            "evaluation_runs",
        )
        if table in available_tables
    }
    runs = rows("runs")
    results = rows("batches")
    inputs = rows("run_inputs")
    roles = rows("project_members")
    versions_by_id = {(v["project"], v["id"]): v for v in versions}
    for table in ("asset_notes", "asset_checks"):
        for record in provenance.get(table, ()):
            if (
                versions_by_id[record["project"], record["version_id"]]["sha256"]
                != record["sha256"]
            ):
                raise ValueError("inconsistent asset provenance")
    indexed = {(b["project"], b["version_id"]): b for b in results}
    jobs = {(r["project"], r["id"]): r for r in runs}
    business = dict(
        versions=versions,
        batches=results,
        run_inputs=inputs,
        dataset_jobs=rows("dataset_jobs"),
        **provenance,
    )
    check_history(jobs, versions_by_id, business)
    selected = {}
    for key, v in versions_by_id.items():
        if v["state"] not in ("ready", "hidden"):
            continue
        manifest = Manifest.model_validate_json(v["manifest"])
        if manifest.version(v["id"]).sha256 != v["sha256"]:
            raise ValueError("inconsistent version")
        if v["batch"]:
            batch = Batch.model_validate_json(v["batch"])
            b = indexed[key]
            run = jobs[v["project"], b["run_id"]]
            if (
                batch.digest() != b["batch_sha256"]
                or batch.batch_index != b["batch_index"]
                or Manifest.from_batch(batch) != manifest
                or batch.binding.run_id != run["id"]
                or batch.binding.project_id != v["project"]
                or batch.binding.config_sha256 != run["config_sha256"]
            ):
                raise ValueError("inconsistent batch")
        if scope != "daily" or v["protected"]:
            selected[key] = "evidence" if scope == "daily" and v["evidence_only"] else "full"

    selected = closure(business, selected)
    for key in selected:
        item = versions_by_id[key]
        if not item["available"] or item["state"] not in ("ready", "hidden"):
            raise ValueError("unavailable committed dependency")
        if not any(r["project"] == key[0] and r["access"] == "owner" for r in roles):
            raise ValueError("missing project authority")
    return dict(
        **business,
        runs=runs,
        project_members=roles,
        trajectory_labels=rows("trajectory_labels"),
        coverage=[dict(project=p, id=i, mode=m) for (p, i), m in sorted(selected.items())],
    )


def pin(db, operation, max_age, *, guarded=False):
    with db.transaction():
        db.execute("SET LOCAL lock_timeout='10s'")
        db.execute("SELECT pg_advisory_xact_lock(581672)")
        if guarded:
            if not db.execute(
                "SELECT public.wb_pin(%s,%s) AS acquired", (operation, max_age)
            ).fetchone()["acquired"]:
                raise RuntimeError("busy or unexpected backup age policy")
            return
        if not db.execute(
            """UPDATE recovery_state SET operation=%s,max_age_seconds=%s,
            issue='copy' WHERE operation IS NULL AND hold IS NULL""",
            (operation, max_age),
        ).rowcount:
            raise RuntimeError("another backup or restoration in progress")


def pending_trials(db):
    return [
        Trial.model_validate_json(row["site"])
        for row in db.execute("""SELECT DISTINCT d.site FROM dispatch d
            JOIN runs r ON (d.project,d.run_id)=(r.project,r.id)
            WHERE r.state NOT IN ('cancelled','completed')""")
    ]


def check_guard(db, names, *, locked=False):
    """Only the empty, non-updatable view in backup.sql may supply the table locks."""
    with db.transaction():
        db.execute("SET LOCAL search_path = pg_catalog")
        role = (
            db.execute("""SELECT count(*) AS valid FROM pg_roles r
            WHERE r.rolname IN ('wb_backup','wb_receipts') AND rolcanlogin
            AND session_user='wb_backup' AND current_user=session_user
            AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls
                OR has_schema_privilege(r.oid,'public','CREATE')
                OR has_database_privilege(r.oid,current_database(),'CREATE')
                OR EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid))
            AND has_function_privilege(r.oid,to_regprocedure('public.wb_pin(text,bigint)'),
                'EXECUTE') = (r.rolname='wb_backup')
            AND has_function_privilege(r.oid,to_regprocedure(
                'public.wb_notice(text,text,timestamptz,jsonb)'),'EXECUTE') = (r.rolname='wb_receipts')
            AND has_function_privilege(r.oid,to_regprocedure(
                'public.wb_invalidate_point(uuid,text,text)'),'EXECUTE') = (r.rolname='wb_receipts')
            """).fetchone()["valid"]
            == 2
        )
        view = db.execute("""SELECT pg_get_viewdef(c.oid) AS body FROM pg_class c
            WHERE relnamespace='public'::regnamespace AND relname='wb_snapshot_guard'
            AND relkind='v' AND reloptions IS NULL AND pg_relation_is_updatable(c.oid,true)=0
            AND has_table_privilege(c.oid,'UPDATE') AND NOT EXISTS (
                SELECT FROM aclexplode(c.relacl) a WHERE a.grantee<>c.relowner
                AND a.privilege_type<>'SELECT' AND (a.privilege_type<>'UPDATE'
                    OR a.grantee<>current_user::regrole OR a.is_grantable))""").fetchone()
        expected = " UNION ALL ".join(
            f"SELECT 1 AS reserved FROM public.{name} WHERE false" for name in sorted(names)
        )
        if not role or not view or " ".join(view["body"].split()) != expected + ";":
            raise ValueError("unexpected backup role or guard view")
        # Check effective rights, including grants on individual columns.
        if db.execute("""SELECT 1 AS forbidden FROM pg_class c
            CROSS JOIN pg_roles r WHERE r.rolname IN ('wb_backup','wb_receipts')
            AND relnamespace='public'::regnamespace
            AND ((relkind IN ('r','p') AND (
                has_table_privilege(r.oid,c.oid,'SELECT') <> (r.rolname='wb_backup')
                OR has_any_column_privilege(r.oid,c.oid,'INSERT,UPDATE,REFERENCES')
                OR (r.rolname='wb_receipts' AND has_any_column_privilege(r.oid,c.oid,'SELECT'))
                OR has_table_privilege(r.oid,c.oid,'DELETE,TRUNCATE,TRIGGER')))
            OR (relkind='S' AND (
                has_sequence_privilege(r.oid,c.oid,'SELECT') <> (r.rolname='wb_backup')
                OR has_sequence_privilege(r.oid,c.oid,'USAGE,UPDATE'))))""").fetchone():
            raise ValueError("unexpected backup grants")
        if locked:
            held = db.execute("""SELECT relname FROM pg_locks l JOIN pg_class c ON c.oid=l.relation
                WHERE l.pid=pg_backend_pid() AND l.granted AND l.mode='ShareLock'
                AND l.locktype='relation' AND l.database=(SELECT oid FROM pg_database
                    WHERE datname=current_database())
                AND c.relnamespace='public'::regnamespace AND relkind IN ('r','p')""")
            if {row["relname"] for row in held} != set(names):
                raise ValueError("missing backup table locks")
        db.execute("SET LOCAL search_path = pg_catalog, public")


@contextmanager
def receipts(db, config):
    """Use the same PG peer, with a separate login only for trusted receipt decisions."""
    guard = config.get("snapshot_guard")
    if guard is None:
        yield db
        return
    if guard != "wb_snapshot_guard":
        raise ValueError("invalid daily backup guard")
    check_guard(db, tables(db))
    path = Path(os.environ["PG_RECEIPT_PASSWORD_FILE"])
    if (
        not path.is_absolute()
        or path.is_symlink()
        or not path.is_file()
        or path.stat().st_mode & 0o077
    ):
        raise ValueError("expected private receipt credential")
    peer = db.info
    password = path.read_text().rstrip("\n")
    if not password:
        raise ValueError("missing receipt credential")
    dsn = make_conninfo(
        os.environ["PG_DSN"],
        user="wb_receipts",
        password=password,
        dbname=peer.dbname,
        host=peer.host,
        hostaddr=peer.hostaddr or None,
        port=peer.port,
    )
    with Database(dsn).session() as writer:
        if (
            writer.info.user != "wb_receipts"
            or not writer.execute(
                "SELECT 1 FROM pg_roles WHERE rolname='wb_receipts' AND current_user=rolname AND session_user=rolname"
            ).fetchone()
        ):
            raise ValueError("unexpected receipt role")
        yield writer


def capture(db, folder, scope, operation, *, guarded=False):
    db.execute("SET TIME ZONE 'UTC'")
    if db.execute("""SELECT 1 FROM pg_namespace WHERE nspname !~ '^pg_'
        AND nspname NOT IN ('public','information_schema')""").fetchone():
        raise ValueError("a dedicated public-schema database is required")
    names = tables(db)
    if not set(FENCES).issubset(names):
        raise ValueError("migrate the site before capturing it")
    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        db.execute("SET LOCAL lock_timeout='10s'")
        # LOCK must precede every query in this repeatable-read transaction.
        if guarded:
            db.execute("LOCK TABLE public.wb_snapshot_guard IN SHARE MODE")
            check_guard(db, names, locked=True)
        else:
            db.execute(
                sql.SQL("LOCK TABLE {} IN SHARE MODE").format(
                    sql.SQL(",").join(sql.Identifier("public", t) for t in names)
                )
            )
        boundary = db.execute(
            """SELECT pg_export_snapshot() AS snapshot,
            pg_current_snapshot()::text AS transactions,pg_current_wal_lsn()::text AS wal,
            clock_timestamp()::text AS at,origin::text FROM recovery_state WHERE operation=%s""",
            (operation,),
        ).fetchone()
        if not boundary or tables(db) != names:
            raise ValueError("changed snapshot fence")
        gate = db.execute("SELECT to_jsonb(a) AS payload FROM admission a").fetchone()["payload"]
        pending = db.execute("""SELECT EXISTS(SELECT FROM versions
            WHERE state IN ('pending','deleting','discarding')) OR EXISTS(SELECT FROM transfers)
            OR EXISTS(SELECT FROM instances) OR EXISTS(SELECT FROM native_jobs WHERE released IS NULL)
            OR EXISTS(SELECT FROM runs WHERE state IN ('running','cancelling')) AS busy""").fetchone()
        if scope != "daily" and (pending["busy"] or gate["window_id"]):
            raise ValueError("drain pending operations before a full snapshot")
        payload = inventory(db, scope)
        snapshots = pending_trials(db) if scope != "daily" else []
        active = db.execute("SELECT * FROM active_bindings ORDER BY project").fetchall()
        size = db.execute("SELECT pg_database_size(current_database()) AS n").fetchone()["n"]
        meta = dict(
            boundary=boundary,
            grants=grants(db),
            bytes=size,
            check=compare_set(db),
            gate=gate,
            pending=pending["busy"],
            active=active,
        )
        client(
            db,
            "pg_dump",
            "--format=custom",
            "--snapshot=" + boundary["snapshot"],
            *("--exclude-table-data=public." + n for n in FENCES),
            "--file",
            folder / "database.dump",
        )
    path = folder / "database.dump"
    with path.open("rb") as stream:
        os.fsync(stream.fileno())
    client(db, "pg_restore", "--list", path)
    meta["dump"] = Member.measure(folder, path.name).model_dump()
    return meta, payload, snapshots


def empty(db, meta):
    db.execute("SET TIME ZONE 'UTC'")
    if (
        tables(db)
        or db.execute("""SELECT 1 FROM pg_class WHERE relnamespace='public'::regnamespace
        UNION ALL SELECT 1 FROM pg_proc WHERE pronamespace='public'::regnamespace""").fetchone()
    ):
        raise ValueError("restore requires an empty target")
    if grants(db) != meta["grants"]:
        raise ValueError("PostgreSQL role, tablespace or privilege declarations differ")


def rebuild(db, folder, meta, point):
    empty(db, meta)
    path = Member.model_validate(meta["dump"]).verify(folder)
    client(db, "pg_restore", "--exit-on-error", "--single-transaction", path)
    with db.transaction():
        # No admission row exists until this transaction has checked both directions.
        db.execute("INSERT INTO recovery_state(hold,issue) VALUES (%s,'isolated')", (point,))
        db.execute("INSERT INTO admission(mode) VALUES ('closed')")
        if compare_set(db) != meta["check"] or grants(db) != meta["grants"]:
            raise ValueError("restored table, identity or privilege mismatch")
        if db.execute("SELECT 1 FROM instances").fetchone():
            raise ValueError("restored stale authorization")


@contextmanager
def publication_journal(db):
    """A fresh target cannot resume uploads from the source S3 instance.

    The publisher uses unqualified journal names. Only this connection sees the
    temporary tables, and no transaction stays open during object transfers.
    Interrupted restores require a fresh target. The dump's public rows remain
    intact for comparison, including historical consumed upload IDs.
    """
    previous = db.execute("SHOW search_path").fetchone()["search_path"]
    with db.transaction():
        db.execute("CREATE TEMP TABLE transfers (LIKE public.transfers INCLUDING ALL)")
        db.execute("CREATE TEMP TABLE parts (LIKE public.parts INCLUDING ALL)")
        db.execute("""ALTER TABLE pg_temp.parts ADD FOREIGN KEY (object_key)
                    REFERENCES pg_temp.transfers (object_key) ON DELETE CASCADE""")
        db.execute("SET search_path TO pg_temp, public")
    try:
        yield
        if db.execute("SELECT FROM pg_temp.transfers LIMIT 1").fetchone() is not None:
            raise ValueError("incomplete recovery publication")
    finally:
        with db.transaction():
            db.execute("SELECT set_config('search_path', %s, false)", (previous,))
            db.execute("DROP TABLE pg_temp.parts, pg_temp.transfers")


def notice(db, operation, issue, *, point=None, data=None, success=False):
    """Compare the pinned intent before crediting a copy. Never mark later requests done."""
    if db.info.user == "wb_receipts":
        if not operation.endswith(":" + point) or success != (issue in (None, "abandoned")):
            raise ValueError("invalid guarded backup notice")
        rows = None
        if data:
            rows = Jsonb(
                [
                    {k: v[k] for k in ("project", "id", "protection_epoch", "sha256")}
                    for v in data["business"]["versions"]
                    if v["protected"]
                ]
            )
        boundary = data["database"]["boundary"]["at"] if data and success else None
        db.execute("SELECT public.wb_notice(%s,%s,%s,%s)", (operation, issue, boundary, rows))
        return
    with db.transaction():
        status = db.execute("SELECT * FROM recovery_state FOR UPDATE").fetchone()
        if not status or status["operation"] != operation:
            raise RuntimeError("changed recovery operation")
        if data:
            with db.cursor() as cur:
                cur.executemany(
                    """INSERT INTO protection_checks AS c
                    SELECT project,id,protection_epoch,sha256,%s,clock_timestamp(),%s
                    FROM versions WHERE project=%s AND id=%s AND protected
                    AND protection_epoch=%s AND sha256=%s
                    ON CONFLICT(project,version_id) DO UPDATE SET epoch=excluded.epoch,
                    sha256=excluded.sha256,point=excluded.point,checked_at=excluded.checked_at,
                    reason=excluded.reason""",
                    [
                        (point, issue, v["project"], v["id"], v["protection_epoch"], v["sha256"])
                        for v in data["business"]["versions"]
                        if v["protected"]
                    ],
                )
        elif issue:
            db.execute(
                """INSERT INTO protection_checks
                SELECT project,id,protection_epoch,sha256,%s,clock_timestamp(),%s
                FROM versions WHERE protected AND state IN ('ready','hidden')
                ON CONFLICT(project,version_id) DO UPDATE SET epoch=excluded.epoch,
                sha256=excluded.sha256,point=excluded.point,checked_at=excluded.checked_at,
                reason=excluded.reason""",
                (point, issue),
            )
        timestamp = data["database"]["boundary"]["at"] if data and success else None
        db.execute(
            """UPDATE recovery_state SET database_at=coalesce(%s,database_at),
            issue=%s,operation=CASE WHEN %s THEN NULL ELSE operation END""",
            (timestamp, issue, success),
        )
