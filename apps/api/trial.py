"""Isolated site composition for the single-workstation trial."""

import json
import os
import secrets
from pathlib import Path
from typing import Annotated

import boto3
import httpx
from botocore.config import Config
from fastapi import Depends, HTTPException
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from apps.api import create_app
from contracts.api import CreateRun, Upload
from contracts.api.trial import Trial
from contracts.execution import Assignment, Binding
from workbench.access import Denied, User, member
from workbench.execution import cluster
from workbench.resources.versions import Registry
from workbench.storage.content import Entry
from workbench.storage.database import Database
from workbench.storage.objects import Objects


def s3(key):
    return boto3.client(
        "s3",
        endpoint_url=os.environ["OBJECT_ENDPOINT"],
        region_name="us-east-1",
        aws_access_key_id=key["accessKey"],
        aws_secret_access_key=key["secretKey"],
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            connect_timeout=4,
            read_timeout=60,
            retries={"max_attempts": 0},
        ),
    )


def database():
    return Database(os.environ["PG_DSN"])


def make_registry(db, keys):
    catalog = {}
    for name, row in json.loads(Path("/config/catalog.json").read_text()).items():
        catalog[row["project"], "trial", name] = Entry(
            Path(row["root"]), Upload.model_validate_json(json.dumps(row["asset"]))
        )
    return Registry(
        db, catalog, Objects(s3(keys["uploader"]), s3(keys["publisher"]), "stage", "final")
    )


def application():
    trial = Trial.model_validate_json(Path("/config/trial.json").read_bytes())
    config = trial.inputs
    auth = Path("/auth")
    db = database()
    registry = make_registry(db, json.loads((auth / "s3.json").read_bytes()))
    kube = cluster.client(os.environ["KUBE_SERVER"], auth)
    owner = (auth / "user").read_text().strip()
    if not owner:
        raise RuntimeError("missing local user")

    def verify(token):
        if secrets.compare_digest(token, owner):
            return User("operator")
        return cluster.review(kube, token, config.namespace, config.account)

    app = create_app(registry, verify)
    Credential = Annotated[HTTPAuthorizationCredentials, Depends(HTTPBearer())]

    @app.exception_handler(httpx.HTTPError)
    def offline(req, exc):
        return JSONResponse({"detail": "cluster identity unavailable"}, 503)

    @app.get("/trial")
    def templates(credentials: Credential):
        with db.session() as conn:
            member(conn, config.project, verify(credentials.credentials), "write")
        return {"project": config.project, "default": trial.default, "selected": trial.selected}

    def job(identity, preparation):
        if not identity:
            raise Denied
        with db.session() as conn:
            row = conn.execute(
                """SELECT j.run_id,j.attempt,r.request,r.config_sha256,r.created_by FROM native_jobs j
              JOIN runs r ON (j.project,j.run_id)=(r.project,r.id)
              WHERE j.project=%s AND j.preparation=%s AND j.pod_uid=%s AND j.released IS NULL
              AND r.state=%s AND (j.preparation OR EXISTS (SELECT 1 FROM instances i WHERE
                (i.project,i.run_id,i.attempt_id,i.pod_uid)=(j.project,j.run_id,j.attempt,j.pod_uid)
                AND i.valid_until>clock_timestamp()))""",
                (
                    config.project,
                    preparation,
                    identity.uid,
                    "preparing" if preparation else "running",
                ),
            ).fetchone()
            if not row:
                raise HTTPException(425, "awaiting verified binding")
            member(conn, config.project, User(row["created_by"]), "write")
            return row

    @app.get("/preparation")
    def prepare(credentials: Credential):
        pod = cluster.review(kube, credentials.credentials, config.namespace, "prepare")
        job(pod, True)
        return {"key": config.digest(), "pod": pod.uid}

    @app.get("/instance")
    def assigned(credentials: Credential):
        pod = cluster.review(kube, credentials.credentials, config.namespace, config.account)
        row = job(pod, False)
        request = CreateRun.model_validate_json(row["request"])
        task = Assignment(
            schema_version="execution/1",
            kind="task",
            config=request.config,
            binding=Binding(
                project_id=config.project,
                run_id=row["run_id"],
                attempt_id=row["attempt"],
                pod_uid=pod.uid,
                config_sha256=row["config_sha256"],
            ),
        )
        return {
            "task": task,
            "retain": trial.retained(request),
            "bundle": config.digest(),
            "sizes": {f.path: f.size for f in config.files.members},
        }

    return app
