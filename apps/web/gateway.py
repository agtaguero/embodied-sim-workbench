"""Loopback gateway for an isolated single-operator trial. Never proxy arbitrary URLs."""

import os
import ssl
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from contracts import Contract, Id, Sha256


class Choice(Contract):
    keep: bool


def gateway(client, origin, preview, dist, peer):
    template = client.get("/trial").raise_for_status().json()
    project = template["project"]
    config = template["default"]["config"]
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
            "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'"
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

    @app.get("/api/trial")
    def trial():
        first = config["work"][0]
        return dict(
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
        return proxy(
            "PUT", "requests/" + key, json=template["selected" if choice.keep else "default"]
        )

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
    def download(version: Id, index: int, sha256: Sha256):
        data = inventory(version)
        members = data["manifest"]["members"]
        if not 0 <= index < len(members) or sha256 != data["version"]["sha256"]:
            raise HTTPException(404)
        video = members[index]["path"].endswith(".mp4")
        return proxy(
            "GET",
            f"versions/{version}/members/{index}",
            "video/mp4" if video else "application/octet-stream",
            params={"sha256": sha256},
        )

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
    )
