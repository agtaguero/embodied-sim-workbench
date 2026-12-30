"""Isolated site composition for the single-workstation trial."""

import base64
import json
import os
import secrets
from io import BytesIO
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
from workbench.datasets.service import for_run
from workbench.execution import cluster, runs
from workbench.execution.inspection import inspection, valid_cpu
from workbench.resources.versions import Registry
from workbench.storage.content import Entry, ObjectLocation, read_catalog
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


def make_registry(db, keys, *, directory=Path("/config")):
    entries, location = read_catalog(directory / "catalog.json")
    location = location or ObjectLocation(stage="stage", final="final", prefix="")
    catalog = {}
    for name, row in entries.items():
        catalog[row["project"], row.get("library", "trial"), name] = Entry(
            Path(row["root"]), Upload.model_validate_json(json.dumps(row["asset"]))
        )
    return Registry(
        db, catalog, Objects(s3(keys["uploader"]), s3(keys["publisher"]), **location.model_dump())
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

    app = create_app(registry, verify, site=trial if trial.recipe else None)
    Credential = Annotated[HTTPAuthorizationCredentials, Depends(HTTPBearer())]

    @app.exception_handler(httpx.HTTPError)
    def offline(req, exc):
        return JSONResponse({"detail": "cluster identity unavailable"}, 503)

    @app.get("/trial")
    def templates(credentials: Credential):
        with db.session() as conn:
            # The gateway also needs this read to start while writes are closed.
            member(conn, config.project, verify(credentials.credentials))
        if trial.evaluation_only:
            return {
                "scheduled": True,
                "project": config.project,
                "evaluation_only": True,
                "binding": trial.digest(),
            }
        return {
            "scheduled": bool(trial.recipe),
            "project": config.project,
            "default": trial.default,
            "selected": trial.selected,
        }

    def job(identity, preparation):
        if not identity:
            raise Denied
        with db.session() as conn:
            row = conn.execute(
                """SELECT j.run_id,j.attempt,r.request,r.config_sha256,r.created_by,r.next_work_id,
              d.site,d.yielding,d.paused,a.mode,a.window_id FROM native_jobs j
              LEFT JOIN dispatch d USING(project,run_id)
              JOIN runs r ON (j.project,j.run_id)=(r.project,r.id) CROSS JOIN admission a
              WHERE a.mode!='closed' AND j.project=%s AND j.preparation=%s AND j.pod_uid=%s AND j.released IS NULL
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
            member(conn, config.project, User(row["created_by"]), "write", finishing=True)
            row["site"] = Trial.model_validate_json(row["site"]) if row["site"] else trial
            return row

    @app.get("/preparation")
    def prepare(credentials: Credential, include_inputs: bool = False):
        pod = cluster.review(kube, credentials.credentials, config.namespace, "prepare")
        row = job(pod, True)
        inputs = row["site"].bundle(CreateRun.model_validate_json(row["request"]))
        # Already dispatched workers require the original two-field response.
        result = {"key": inputs.digest(), "pod": pod.uid}
        if include_inputs:
            result["inputs"] = inputs
        return result

    @app.get("/instance")
    def assigned(credentials: Credential):
        pod = cluster.review(kube, credentials.credentials, config.namespace, config.account)
        row = job(pod, False)
        request = CreateRun.model_validate_json(row["request"])
        pinned = row["site"]
        inputs = pinned.bundle(request)
        native = pinned.native(request)
        plan = None
        if not request.requirements.gpus:
            with db.session() as conn:
                plan = for_run(conn, config.project, row["run_id"])
            if not valid_cpu(pinned, request, plan):
                raise Denied
        resume = {}
        if request.config.evaluation and request.config.evaluation.benchmark == "robotwin":
            with db.session() as conn:
                history = runs.submissions(conn, config.project, row["run_id"])
            start = history[-1].batch.results[-1].measurement.next_seed if history else 100000
            resume = {"start_seed": start}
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
            **resume,
            "retain": pinned.retained(request) if request.requirements.gpus else (),
            **({"recipe": native.recipe} if native else {}),
            **({"dataset": plan} if plan else {}),
            "bundle": inputs.digest(),
            "sizes": {f.path: f.size for f in inputs.files.members},
            **({"inventory": inputs.inventory} if inputs.inventory else {}),
        }

    @app.get("/boundary")
    def boundary(credentials: Credential):
        row = job(
            cluster.review(kube, credentials.credentials, config.namespace, config.account), False
        )
        reason = (
            "paused"
            if row["paused"]
            else "maintenance"
            if row["mode"] != "open"
            else "window"
            if row["window_id"]
            else row["yielding"]
        )
        return {"attempt": row["attempt"], "next": row["next_work_id"], "yielding": reason}

    @app.get("/source")
    def source(credentials: Credential):
        def identify():
            row = job(
                cluster.review(kube, credentials.credentials, config.namespace, config.account),
                False,
            )
            return row, User(row["created_by"])

        row, user = identify()
        req = CreateRun.model_validate_json(row["request"])
        if len(req.sources) != 1 or req != inspection(row["site"], req.sources[0]):
            raise Denied
        ref = req.sources[0]
        info = registry.inspect(config.project, user, ref.version_id)
        item = info.manifest.members[0]
        if len(info.manifest.members) != 1 or info.external or item.size > 2**20:
            raise Denied
        stream = BytesIO()
        registry.read(config.project, lambda: identify()[1], ref, 0, stream)
        return {"member": item, "data": base64.b64encode(stream.getvalue()).decode()}

    return app
