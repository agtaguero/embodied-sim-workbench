import json
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import boto3
import httpx
import psycopg
import pytest
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi.testclient import TestClient

from apps.api import create_app
from contracts.api import Manifest
from contracts.api.trial import Inputs, Trial
from contracts.artifacts import Member
from workbench.access import Pod, User
from workbench.execution import gates
from workbench.resources.versions import Registry
from workbench.storage.database import Database
from workbench.storage.objects import Objects


def client(credentials):
    return boto3.client(
        "s3",
        region_name="us-east-1",
        endpoint_url="http://sea:8333",
        aws_access_key_id=credentials["accessKey"],
        aws_secret_access_key=credentials["secretKey"],
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=2,
            read_timeout=20,
            retries={"max_attempts": 0},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )


@pytest.fixture(scope="session")
def services():
    password = Path("/fixtures/password").read_text().strip()
    database = Database(
        f"host=db dbname=postgres user=postgres password={password} connect_timeout=2"
    )
    keys = json.loads(Path("/fixtures/s3.json").read_text())["identities"]
    clients = {row["name"]: client(row["credentials"][0]) for row in keys}
    for attempt in range(60):
        try:
            with database.session() as db:
                assert db.info.server_version == 160016
            clients["bootstrap"].list_buckets()
            break
        except (psycopg.OperationalError, BotoCoreError, ClientError):
            if attempt == 59:
                raise
            time.sleep(0.5)
    database.initialize()
    for bucket in ("stage", "final"):
        clients["bootstrap"].create_bucket(Bucket=bucket)
    return database, clients


@dataclass
class Site:
    api: TestClient
    registry: Registry
    project: str
    tokens: dict

    @property
    def db(self):
        return self.registry.database

    @property
    def objects(self):
        return self.registry.objects

    def call(self, method, path, body=None, *, who="owner", code=200, project=None):
        if hasattr(body, "model_dump"):
            body = body.model_dump(mode="json")
        response = self.api.request(
            method,
            f"/v1/projects/{project or self.project}/{path}",
            json=body,
            headers={"Authorization": f"Bearer {who}"},
        )
        assert response.status_code == code, (response.status_code, response.text[:400])
        if response.headers.get("content-type") == "application/octet-stream":
            return response.content
        return response.json()

    def stage(self, key, content, index=0, *, who="owner"):
        grant = self.call("POST", f"uploads/{key}/members/{index}", who=who)
        assert grant["size"] == len(content)
        response = httpx.put(grant["url"], content=content, timeout=20)
        assert response.status_code == 200, response.text[:200]
        return grant


@pytest.fixture
def site(services):
    db, clients = services
    project = uuid4().hex
    tokens = {
        "owner": User("alice"),
        "reader": User("bob"),
        "editor": User("carol"),
        "other": User("dave"),
        "worker": Pod(uuid4().hex),
    }
    with db.session() as conn:
        for role in ("owner", "editor", "reader"):
            conn.execute(
                "INSERT INTO project_members VALUES (%s,%s,%s)",
                (project, tokens[role].subject, role),
            )
        conn.execute("INSERT INTO project_members VALUES (%s,'dave','owner')", (project + "2",))
    objects = Objects(clients["uploader"], clients["publisher"], "stage", "final")
    registry = Registry(db, {}, objects)
    with TestClient(create_app(registry, tokens.get)) as api:
        yield Site(api, registry, project, tokens)


@pytest.fixture
def request_body(site, task):
    from contracts.api import Upload
    from workbench.storage.content import Entry

    from ..scenario import NATIVE, request_for

    root = Path(__file__).parents[2] / "fixtures"
    source = Member.measure(root, "native.jsonl")
    manifest = Manifest(members=(source,))
    for kind in ("material", "weights"):
        site.registry.catalog[site.project, "fixtures", kind] = Entry(
            root, Upload(kind=kind, manifest=manifest)
        )
        site.call(
            "PUT",
            f"versions/{kind}/external",
            {"library": "fixtures", "entry": kind, "sha256": source.sha256},
        )
    site.call(
        "PUT",
        f"versions/{NATIVE.version_id}/external",
        {"library": "fixtures", "entry": "material", "sha256": NATIVE.sha256},
    )
    return request_for(task)


@pytest.fixture
def running(site, request_body):
    from contracts.execution import Binding

    run = site.call("PUT", "requests/one", request_body)
    binding = Binding(
        project_id=site.project,
        run_id=run["run_id"],
        config_sha256=run["config_sha256"],
        pod_uid=site.tokens["worker"].uid,
        attempt_id="attempt-1",
    )
    with site.db.session() as db, db.transaction():
        db.execute(
            "UPDATE runs SET state='running' WHERE project=%s AND id=%s",
            (site.project, binding.run_id),
        )
        db.execute("UPDATE preparations SET pending=false WHERE project=%s", (site.project,))
        db.execute(
            "INSERT INTO instances VALUES (%s,%s,%s,%s,now()+interval '1 hour')",
            (site.project, binding.run_id, binding.attempt_id, binding.pod_uid),
        )
    return binding


@pytest.fixture
def enabled(site, request_body):
    ref = request_body.config.task
    data = Member(path="data", size=1, sha256=sha256(b"a").hexdigest())
    roles = {
        p.role: "local/image@sha256:" + p.image_sha256 for p in request_body.config.participants
    }
    inputs = Inputs(
        project=site.project,
        node="node",
        namespace="lab",
        account="worker",
        code=ref.sha256,
        images={**roles, "data": "local/data@sha256:" + ref.sha256},
        files=Manifest(members=(data,)),
    )
    default = request_body.model_copy(
        update={"requirements": request_body.requirements.model_copy(update={"gpus": 1})}
    )
    selected = default.model_copy(
        update={"config": default.config.model_copy(update={"protocol": default.sources[0]})}
    )
    trial = Trial(
        inputs=inputs,
        default=default,
        selected=selected,
        root="/lab",
        minimum_mib=14000,
        control_url="https://test",
        recipe=ref,
    )
    with site.db.session() as db:
        gates.activate(db, trial)
    with TestClient(create_app(site.registry, site.tokens.get, site=trial)) as api:
        site.api = api
        yield trial
    with site.db.session() as db:
        db.execute("UPDATE admission SET mode='open',window_id=NULL,window_until=NULL")
        db.execute("UPDATE dispatch SET paused=true WHERE project=%s", (site.project,))
