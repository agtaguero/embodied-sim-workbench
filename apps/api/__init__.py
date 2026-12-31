"""Compose the control API with a site-provided, fail-closed credential verifier."""

import json
from collections.abc import Callable
from tempfile import SpooledTemporaryFile
from typing import Annotated, BinaryIO, Literal

import psycopg
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BeforeValidator

from apps.api import assets
from apps.streaming import Download, MemberResponse
from contracts import Id, Sha256, Version
from contracts.api import CreateRun, External, Grant, Inventory, Run, Upload
from contracts.api.datasets import Export, Inspect
from contracts.api.evaluation import Selection
from contracts.api.production import Control, Preview
from contracts.api.protection import BatchChoice, Protection
from contracts.artifacts import Batch
from workbench.access import Conflict, Denied, Missing, Pod, User, member
from workbench.datasets import service as datasets
from workbench.execution import catalog, evaluations, queue, retention, runs
from workbench.execution.inspection import dataset_request, inspection
from workbench.execution.interaction import Sessions
from workbench.resources import protection
from workbench.resources.versions import Registry
from workbench.storage.content import Mismatch


def wire(model):
    # FastAPI already decoded the body. Strict tuples accept arrays only in JSON mode.
    return BeforeValidator(
        lambda value: model.model_validate_json(json.dumps(value, allow_nan=False))
    )


def buffer():
    with SpooledTemporaryFile(max_size=1024 * 1024) as stream:
        yield stream


def chunks(stream):
    while block := stream.read(1024 * 1024):
        yield block


def create_app(
    registry: Registry, verify: Callable[[str], User | Pod | None], *, site=None
) -> FastAPI:
    app = FastAPI(title="Workbench", version="1")
    router = APIRouter(prefix="/v1/projects/{project}")

    def credentials(
        request: Request, token: Annotated[HTTPAuthorizationCredentials, Depends(HTTPBearer())]
    ):
        original = None

        def identify():
            nonlocal original
            identity = verify(token.credentials)
            if not isinstance(identity, (User, Pod)) or (
                original is not None and identity != original
            ):
                raise HTTPException(401, "invalid or expired identity")
            if site and site.evaluation_only and request.method != "GET":
                # Use the resolved handler, including for encoded paths. The regular
                # project, binding and live-instance checks still apply in each handler.
                allowed = (
                    (batch, stage, commit)
                    if isinstance(identity, Pod)
                    else (evaluate, control, cancel, batch_protection)
                )
                if request.scope["endpoint"] not in allowed:
                    raise Denied
            original = identity
            return identity

        return identify

    Auth = Annotated[Callable, Depends(credentials)]

    def authorize_run(db, project, actor, run_id):
        """An allowed endpoint must not mutate a run outside this installation."""
        if not site or not site.evaluation_only:
            return
        member(db, project, actor)
        row = db.execute(
            """SELECT r.request FROM runs r JOIN active_bindings a USING (project)
            WHERE r.project=%s AND r.id=%s AND a.template=%s FOR SHARE OF a""",
            (project, run_id, site.digest()),
        ).fetchone()
        if project != site.inputs.project or not row:
            raise Denied
        try:
            profile = site.profile(CreateRun.model_validate_json(row["request"]))
        except ValueError as exc:
            raise Denied from exc
        if not profile:
            raise Denied

    @app.exception_handler(Denied)
    def denied(request, exc):
        return JSONResponse({"detail": "not authorized"}, 403)

    @app.exception_handler(Missing)
    def missing(request, exc):
        return JSONResponse({"detail": "not found"}, 404)

    @app.exception_handler(Conflict)
    def conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, 409)

    @app.exception_handler(Mismatch)
    def mismatch(request, exc):
        return JSONResponse({"detail": "missing or conflicting content"}, 409)

    @app.exception_handler(psycopg.Error)
    @app.exception_handler(BotoCoreError)
    @app.exception_handler(ClientError)
    def unavailable(request, exc):
        if isinstance(exc, ClientError) and exc.response["Error"]["Code"] == "NoSuchKey":
            return JSONResponse({"detail": "staged member missing"}, 409)
        return JSONResponse({"detail": "storage status unknown, recheck original request"}, 503)

    @router.put("/versions/{version_id}/external")
    def register(project: Id, version_id: Id, body: External, auth: Auth) -> Inventory:
        return registry.register(project, auth, version_id, body)

    @router.get("/versions/{version_id}")
    def inventory(project: Id, version_id: Id, auth: Auth) -> Inventory:
        return registry.inspect(project, auth(), version_id)

    @router.get("/protection")
    def protection_report(project: Id, auth: Auth) -> Protection:
        with registry.database.session() as db, db.transaction():
            member(db, project, auth())
            return Protection.model_validate(protection.summary(db, project))

    @router.get("/versions/{version_id}/members/{index}", response_class=StreamingResponse)
    def read(
        request: Request,
        project: Id,
        version_id: Id,
        index: int,
        sha256: Sha256,
        auth: Auth,
        stream: Annotated[BinaryIO, Depends(buffer)],
    ):
        ref = Version(version_id=version_id, sha256=sha256)
        transfer = Download(request)
        registry.read(project, auth, ref, index, stream, select=transfer.select)
        return MemberResponse(
            chunks(stream),
            status_code=transfer.status,
            headers=transfer.headers,
            media_type="application/octet-stream",
        )

    @router.delete("/versions/{version_id}")
    def hide(project: Id, version_id: Id, auth: Auth) -> Inventory:
        return registry.change(project, auth(), version_id, site=site)

    @router.put("/versions/{version_id}/collection", status_code=202)
    def collect(
        project: Id, version_id: Id, discard: bool, auth: Auth, release: Sha256 | None = None
    ):
        actor = auth()
        with registry.database.session(project, version_id) as db, db.transaction():
            retention.schedule(
                db, project, actor, version_id, discard=discard, release=release, site=site
            )
        return {"queued": version_id}

    @router.put("/versions/{version_id}/protection")
    def protect(
        project: Id, version_id: Id, enabled: bool, auth: Auth, sha256: Sha256 | None = None
    ) -> Inventory:
        return registry.change(project, auth(), version_id, protect=enabled, expected=sha256)

    @router.put("/runs/{run_id}/protection")
    def batch_protection(
        project: Id, run_id: Id, body: Annotated[BatchChoice, wire(BatchChoice)], auth: Auth
    ) -> Version:
        actor = auth()
        with registry.database.session(project, body.version.version_id) as db, db.transaction():
            authorize_run(db, project, actor, run_id)
            return protection.select_batch(db, project, actor, run_id, body)

    @router.put("/uploads/{upload_id}")
    def reserve(
        project: Id, upload_id: Id, body: Annotated[Upload, wire(Upload)], auth: Auth
    ) -> Version:
        return registry.reserve(project, auth(), upload_id, body)

    @router.put("/batches/{upload_id}")
    def batch(
        project: Id, upload_id: Id, body: Annotated[Batch, wire(Batch)], auth: Auth
    ) -> Version:
        return registry.reserve(project, auth(), upload_id, body)

    @router.post("/uploads/{upload_id}/members/{index}")
    def stage(project: Id, upload_id: Id, index: int, auth: Auth) -> Grant:
        return registry.grant(project, auth(), upload_id, index)

    @router.post("/uploads/{upload_id}/commit")
    def commit(project: Id, upload_id: Id, auth: Auth) -> Version:
        return registry.publish(project, auth, upload_id)

    @router.put("/requests/{key}")
    def create(
        project: Id,
        key: Id,
        body: Annotated[CreateRun, wire(CreateRun)],
        auth: Auth,
        interactive: bool = False,
    ) -> Run:
        actor = auth()
        with registry.database.session() as db, db.transaction():
            if body.config.evaluation:
                raise Conflict("choose an installed evaluation through the catalogue")
            if site:
                return queue.enqueue(db, project, actor, key, body, site, interactive)
            return runs.create(db, project, actor, key, body)

    sessions = Sessions()

    @router.get("/benchmarks")
    def benchmarks(project: Id, auth: Auth):
        with registry.database.session() as db, db.transaction():
            return catalog.benchmarks(db, project, auth(), site)

    @router.put("/evaluations/{key}")
    def evaluate(project: Id, key: Id, body: Annotated[Selection, wire(Selection)], auth: Auth):
        with registry.database.session() as db, db.transaction():
            return evaluations.enqueue(db, project, auth(), key, body, site)

    @router.get("/evaluations")
    def recent(
        project: Id,
        auth: Auth,
        before: Annotated[int, Query(gt=0, le=2**63 - 1)] = 2**63 - 1,
        limit: Annotated[int, Query(gt=0, le=100)] = 20,
    ):
        with registry.database.session() as db:
            return evaluations.listing(db, project, auth(), before, limit)

    @router.get("/evaluations/{key}")
    def summary(project: Id, key: Id, auth: Auth):
        with registry.database.session() as db:
            return evaluations.report(db, project, auth(), key)

    @router.get("/production")
    def production(project: Id, auth: Auth):
        with registry.database.session() as db, db.transaction():
            return catalog.demonstrations(db, project, auth(), site)

    @router.put("/production/{recipe}/{key}")
    def produce(project: Id, recipe: Id, key: Id, auth: Auth) -> Run:
        actor = auth()
        if not site or project != site.inputs.project:
            raise Missing
        with registry.database.session() as db, db.transaction():
            member(db, project, actor, "write")
            item = next((i for i in site.production if i.digest() == recipe), None)
            if not item:
                raise Conflict("native production unavailable")
            return queue.enqueue(db, project, actor, key, item.request, site)

    @router.get("/runs/{run_id}/preview")
    def preview(project: Id, run_id: Id, auth: Auth) -> Preview:
        with registry.database.session() as db:
            channel, _ = sessions.active(db, (project, run_id), auth())
        return channel.read()

    @router.post("/runs/{run_id}/control")
    def command(
        project: Id, run_id: Id, body: Annotated[Control, wire(Control)], auth: Auth
    ) -> Preview:
        with registry.database.session() as db:
            channel, reason = sessions.active(db, (project, run_id), auth(), body.attempt)
        if reason and body.kind == "start":
            raise Conflict("device release pending")
        return channel.send(body)

    @router.post("/runs/{run_id}/exchange")
    def exchange(project: Id, run_id: Id, body: Preview, auth: Auth):
        with registry.database.session() as db:
            channel, reason = sessions.active(
                db, (project, run_id), auth(), body.attempt, worker=True
            )
        return channel.exchange(body, reason)

    @router.get("/datasets")
    def library(project: Id, auth: Auth):
        with registry.database.session() as db, db.transaction():
            return datasets.catalog(db, project, auth())

    @router.get("/datasets/{version_id}")
    def dataset_version(project: Id, version_id: Id, sha256: Sha256, auth: Auth):
        with registry.database.session() as db, db.transaction():
            return datasets.details(
                db, project, auth(), Version(version_id=version_id, sha256=sha256)
            )

    def submit_dataset(project, key, auth, resolve, body):
        if not site or not site.recipe or site.inputs.project != project:
            raise Missing
        actor = auth()
        with registry.database.session() as db, db.transaction():
            member(db, project, actor, "write")
            plan = resolve(db, project, body)
            return queue.enqueue(
                db, project, actor, key, dataset_request(site, plan), site, dataset=plan
            )

    @router.put("/datasets/quality/{key}")
    def quality(project: Id, key: Id, body: Annotated[Inspect, wire(Inspect)], auth: Auth) -> Run:
        return submit_dataset(project, key, auth, datasets.inspect_plan, body)

    @router.put("/datasets/export/{key}")
    def export(project: Id, key: Id, body: Annotated[Export, wire(Export)], auth: Auth) -> Run:
        return submit_dataset(project, key, auth, datasets.export_plan, body)

    @router.get("/dataset-inputs/{index}/{part}", response_class=StreamingResponse)
    def dataset_member(
        project: Id, index: int, part: int, auth: Auth, stream: Annotated[BinaryIO, Depends(buffer)]
    ):
        datasets.input_member(registry, project, auth, index, part, stream)
        return StreamingResponse(chunks(stream), media_type="application/octet-stream")

    @router.put("/inspections/{key}")
    def inspect_file(project: Id, key: Id, body: Version, auth: Auth) -> Run:
        if not site or not site.recipe:
            raise Missing
        actor = auth()
        with registry.database.session() as db, db.transaction():
            return queue.enqueue(db, project, actor, key, inspection(site, body), site)

    @router.get("/runs")
    def listing(
        project: Id,
        auth: Auth,
        before: Annotated[int, Query(gt=0, le=2**63 - 1)] = 2**63 - 1,
        limit: Annotated[int, Query(gt=0, le=100)] = 20,
    ):
        actor = auth()
        with registry.database.session() as db, db.transaction():
            return queue.listing(db, project, actor, before, limit)

    @router.get("/runs/{run_id}/status")
    def status(project: Id, run_id: Id, auth: Auth):
        actor = auth()
        with registry.database.session() as db, db.transaction():
            return queue.status(db, (project, run_id), actor)

    @router.post("/runs/{run_id}/actions/{action}")
    def control(project: Id, run_id: Id, action: Literal["pause", "resume", "retry"], auth: Auth):
        actor = auth()
        with registry.database.session() as db, db.transaction():
            authorize_run(db, project, actor, run_id)
            queue.command(db, (project, run_id), actor, action)
            return queue.status(db, (project, run_id), actor)

    @router.get("/runs/{run_id}")
    def get(project: Id, run_id: Id, auth: Auth) -> Run:
        actor = auth()
        with registry.database.session() as db, db.transaction():
            member(db, project, actor)
            return runs.snapshot(db, project, run_id)

    @router.post("/runs/{run_id}/cancel")
    def cancel(project: Id, run_id: Id, auth: Auth) -> Run:
        actor = auth()
        with registry.database.session() as db, db.transaction():
            authorize_run(db, project, actor, run_id)
            return runs.cancel(db, project, actor, run_id)

    assets.mount(router, registry, site, Auth, wire)
    app.include_router(router)
    return app
