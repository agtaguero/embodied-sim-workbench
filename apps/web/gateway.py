"""Loopback gateway for a single-operator site. Never proxy arbitrary URLs."""

import json
import os
import ssl
import time
from hashlib import sha256 as checksum
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from apps.web import assets_gateway
from contracts import Contract, Id, Sha256, Version


class Choice(Contract):
    keep: bool
    interactive: bool = False
    revision: Sha256 | None = None


def revision(template):
    return checksum(json.dumps(template, sort_keys=True, allow_nan=False).encode()).hexdigest()


def startup_template(client):
    """The API and gateway can be installed together. Never replay a write."""
    for delay in (0.5, 1, 2, 4, 8):
        try:
            return client.get("/trial").raise_for_status().json()
        except httpx.ConnectError:
            time.sleep(delay)
    return client.get("/trial").raise_for_status().json()


def gateway(client, origin, preview, dist, peer, *, environment="development"):
    if environment not in ("development", "qualification", "live"):
        raise ValueError("unknown site environment")
    initial = startup_template(client)
    project = initial["project"]
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])

    @app.middleware("http")
    async def same_origin(request: Request, call_next):
        if request.client is None or request.client.host != peer:
            return Response(status_code=403)
        if request.headers.get("host") != origin.removeprefix("http://") or (
            request.method != "GET" and request.headers.get("origin") != origin
        ):
            return Response(status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; object-src 'none'; base-uri 'none'"
        )
        return response

    @app.exception_handler(httpx.HTTPError)
    def offline(request, exc):
        return Response(status_code=503)

    def proxy(method, path, media="application/json", **kwargs):
        response = client.request(method, f"/v1/projects/{project}/" + path, **kwargs)
        return Response(
            response.content,
            response.status_code,
            media_type=media if response.is_success else "application/json",
        )

    def current():
        # The old control pod can still be serving when a new gateway starts.
        template = client.get("/trial").raise_for_status().json()
        if template["project"] != project:
            raise HTTPException(503, "project binding changed")
        return template

    @app.get("/api/trial")
    def trial():
        template = current()
        if template.get("evaluation_only"):
            return dict(
                revision=revision(template),
                scheduled=True,
                evaluation_only=True,
                binding=template["binding"],
                environment=environment,
            )
        config = template["default"]["config"]
        first = config["work"][0]
        return dict(
            revision=revision(template),
            environment=environment,
            scheduled=template.get("scheduled", False),
            instruction=first["instruction"],
            seed=first["seed"],
            weights=config["policy"]["weights"],
            work=[w["work_id"] for w in config["work"]],
        )

    @app.get("/preview/{camera}")
    def image(camera: Literal["0", "1"]):
        return FileResponse(preview / ("image.png" if camera == "0" else "wrist_image.png"))

    @app.put("/api/requests/{key}")
    def submit(key: Id, choice: Choice):
        template = current()
        if template.get("evaluation_only"):
            raise HTTPException(403, "example not enabled")
        if revision(template) != (choice.revision or revision(initial)):
            raise HTTPException(412, "reload the changed evaluation template")
        return proxy(
            "PUT",
            "requests/" + key,
            params={"interactive": choice.interactive},
            json=template["selected" if choice.keep else "default"],
        )

    @app.get("/api/production")
    def production():
        return proxy("GET", "production")

    @app.put("/api/production/{digest}/{key}")
    def create_native(digest: Sha256, key: Id):
        return proxy("PUT", f"production/{digest}/{key}")

    @app.get("/api/runs/{run_id}/preview")
    def frame(run_id: Id):
        return proxy("GET", f"runs/{run_id}/preview")

    async def limited_json(request, limit):
        if request.headers.get("content-type") != "application/json":
            raise HTTPException(415)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > limit:
                raise HTTPException(413)
            body.extend(chunk)
        return dict(content=bytes(body), headers={"Content-Type": "application/json"})

    @app.get("/api/benchmarks")
    def benchmarks():
        return proxy("GET", "benchmarks")

    @app.put("/api/evaluations/{key}")
    async def evaluate(key: Id, request: Request):
        return await run_in_threadpool(
            proxy, "PUT", f"evaluations/{key}", **await limited_json(request, 128 * 1024)
        )

    @app.get("/api/evaluations")
    def evaluations(before: int = 2**63 - 1):
        return proxy("GET", "evaluations", params={"before": before})

    @app.get("/api/evaluations/{key}")
    def evaluation(key: Id):
        return proxy("GET", f"evaluations/{key}")

    @app.post("/api/runs/{run_id}/control")
    async def send(run_id: Id, request: Request):
        return await run_in_threadpool(
            proxy, "POST", f"runs/{run_id}/control", **await limited_json(request, 2048)
        )

    @app.get("/api/datasets")
    def datasets():
        return proxy("GET", "datasets")

    @app.get("/api/protection")
    def receipts():
        return proxy("GET", "protection")

    @app.put("/api/runs/{run_id}/protection")
    async def batch_protection(run_id: Id, request: Request):
        return await run_in_threadpool(
            proxy, "PUT", f"runs/{run_id}/protection", **await limited_json(request, 2048)
        )

    @app.get("/api/datasets/{version}")
    def dataset(version: Id, sha256: Sha256):
        return proxy("GET", "datasets/" + version, params={"sha256": sha256})

    @app.put("/api/datasets/{kind}/{key}")
    async def compose(kind: Literal["quality", "export"], key: Id, request: Request):
        return await run_in_threadpool(
            proxy, "PUT", f"datasets/{kind}/{key}", **await limited_json(request, 65536)
        )

    @app.put("/api/datasets/{version}/protection/selection")
    def protection(version: Id, sha256: Sha256, enabled: bool):
        result = client.get(f"/v1/projects/{project}/datasets/{version}", params={"sha256": sha256})
        if not result.is_success or not result.json()["export"]:
            raise HTTPException(404)
        return proxy(
            "PUT", f"versions/{version}/protection", params={"sha256": sha256, "enabled": enabled}
        )

    @app.get("/api/runs")
    def listing(before: int = 2**63 - 1):
        return proxy("GET", "runs", params={"limit": 11, "before": before})

    @app.get("/api/runs/{run_id}/status")
    def status(run_id: Id, include_logs: bool = True):
        response = proxy("GET", f"runs/{run_id}/status")
        if include_logs or response.status_code != 200:
            return response
        detail = json.loads(response.body)
        for attempt in detail["attempts"]:
            attempt["log"] = None
        return JSONResponse(detail)

    @app.post("/api/runs/{run_id}/{action}")
    def command(run_id: Id, action: Literal["cancel", "pause", "resume", "retry"]):
        suffix = action if action == "cancel" else "actions/" + action
        return proxy("POST", f"runs/{run_id}/" + suffix)

    @app.put("/api/inputs/{key}")
    async def upload(key: Id, request: Request):
        length = request.headers.get("content-length", "")
        if not length.isdecimal() or not 0 < int(length) <= 2**20:
            raise HTTPException(413)
        payload = await request.body()
        if len(payload) != int(length):
            raise HTTPException(400)
        from starlette.concurrency import run_in_threadpool

        return await run_in_threadpool(publish, key, payload)

    def publish(key, payload):
        url = f"/v1/projects/{project}/uploads/input-{key}"
        file = {"path": "input.bin", "sha256": checksum(payload).hexdigest(), "size": len(payload)}
        result = client.put(url, json={"kind": "material", "manifest": {"members": [file]}})
        if not result.is_success:
            raise HTTPException(result.status_code)
        grant = client.post(url + "/members/0")
        if grant.is_success:
            auth = grant.json()
            if auth["size"] != len(payload):
                raise HTTPException(409)
            # One-use object grant, without the control credential or proxy environment.
            httpx.put(auth["url"], content=payload, trust_env=False, timeout=30).raise_for_status()
        elif grant.status_code != 409:
            raise HTTPException(grant.status_code)
        committed = client.post(url + "/commit").raise_for_status().json()
        if committed != result.json():
            raise HTTPException(409)
        return committed

    @app.put("/api/inspections/{key}")
    def inspect_file(key: Id, version: Version):
        return proxy("PUT", "inspections/" + key, json=version.model_dump())

    @app.get("/api/runs/{run_id}")
    def run(run_id: Id):
        return proxy("GET", "runs/" + run_id)

    def inventory(version):
        result = client.get(f"/v1/projects/{project}/versions/{version}").raise_for_status().json()
        if result["kind"] != "result" or not result["available"]:
            raise HTTPException(404)
        return result

    @app.get("/api/versions/{version}")
    def inspect(version: Id):
        return inventory(version)

    @app.get("/api/versions/{version}/members/{index}")
    def download(
        version: Id, index: int, sha256: Sha256, request: Request, stack: assets_gateway.Transfers
    ):
        data = inventory(version)
        members = data["manifest"]["members"]
        if not 0 <= index < len(members) or sha256 != data["version"]["sha256"]:
            raise HTTPException(404)
        path = members[index]["path"]
        return assets_gateway.stream_member(
            client,
            f"/v1/projects/{project}/versions/{version}/members/{index}",
            sha256,
            request,
            stack,
            media={".mp4": "video/mp4", ".zip": "application/zip"}.get(
                Path(path).suffix, "application/octet-stream"
            ),
        )

    assets_gateway.mount(app, client, project, proxy, limited_json)
    app.mount("/", StaticFiles(directory=dist, html=True))
    return app


def application():
    auth = Path("/auth")
    client = httpx.Client(
        base_url=os.environ["CONTROL"],
        trust_env=False,
        verify=ssl.create_default_context(cafile=str(auth / "api.crt")),
        timeout=60,
        headers={"Authorization": "Bearer " + (auth / "user").read_text().strip()},
    )
    return gateway(
        client,
        "http://127.0.0.1:" + os.environ["WEB_PORT"],
        Path("/preview"),
        Path("/dist"),
        os.environ["WEB_PEER"],
        environment=os.environ.get("WEB_ENVIRONMENT", "development"),
    )
