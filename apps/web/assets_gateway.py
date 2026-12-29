"""Project-pinned library gateway. Object grants stay within this process."""

from hashlib import sha256 as checksum
from typing import Literal

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from contracts import Id, Sha256


def length(request):
    value = request.headers.get("content-length", "")
    if not value.isdecimal() or len(value) > 16:
        raise HTTPException(411)
    return int(value)


def mount(app, client, project, proxy, limited_json):
    @app.get("/api/assets")
    def listing(
        kind: Literal["material", "weights"],
        q: str = "",
        after: Id | None = None,
        show_hidden: bool = False,
    ):
        params = {"kind": kind, "q": q, "show_hidden": show_hidden}
        if after:
            params["after"] = after
        return proxy("GET", "assets", params=params)

    @app.get("/api/assets/catalog")
    def catalog(kind: Literal["material", "weights"], q: str = "", page: int = 0):
        return proxy("GET", "assets/catalog", params={"kind": kind, "q": q, "page": page})

    @app.get("/api/assets/{version}/detail")
    def detail(version: Id, sha256: Sha256):
        return proxy("GET", f"assets/{version}/detail", params={"sha256": sha256})

    @app.post("/api/assets/{version}/check")
    def check(version: Id, sha256: Sha256):
        return proxy("POST", f"assets/{version}/check", params={"sha256": sha256}, timeout=1800)

    async def submit(request, method, path):
        return await run_in_threadpool(
            proxy, method, path, timeout=1800, **await limited_json(request, 2**20)
        )

    @app.put("/api/assets/{version}/external")
    async def register(version: Id, request: Request):
        return await submit(request, "PUT", f"assets/{version}/external")

    @app.put("/api/assets/source")
    async def declare(request: Request):
        return await submit(request, "PUT", "assets/source")

    @app.post("/api/assets/decisions")
    async def decide(request: Request):
        return await submit(request, "POST", "assets/decisions")

    @app.post("/api/assets/hash")
    async def measure(request: Request):
        """An incremental digest for large local files. No file or path is retained."""
        expected = length(request)
        size = 0
        digest = checksum()
        async for chunk in request.stream():
            digest.update(chunk)
            size += len(chunk)
        if size != expected:
            raise HTTPException(400)
        return {"sha256": digest.hexdigest(), "size": size}

    @app.put("/api/assets/{version}/upload")
    async def reserve(version: Id, request: Request):
        return await submit(request, "PUT", f"uploads/{version}")

    @app.put("/api/assets/{version}/members/{index}")
    async def transfer(version: Id, index: int, request: Request):
        size = length(request)
        grant = await run_in_threadpool(
            client.post, f"/v1/projects/{project}/uploads/{version}/members/{index}"
        )
        if grant.status_code == 409:
            # A retry after a lost acknowledgement must still confirm registration via commit.
            return {"closed": True}
        if not grant.is_success:
            raise HTTPException(grant.status_code)
        auth = grant.json()
        if auth["size"] != size:
            raise HTTPException(409)
        async with httpx.AsyncClient(trust_env=False, timeout=120) as uploader:
            response = await uploader.put(
                auth["url"], headers={"Content-Length": str(size)}, content=request.stream()
            )
            response.raise_for_status()
        return {"closed": False}

    @app.post("/api/assets/{version}/commit")
    def commit(version: Id):
        return proxy("POST", f"uploads/{version}/commit", timeout=1800)

    @app.get("/api/assets/{version}/members/{index}")
    def download(version: Id, index: int, sha256: Sha256):
        url = f"/v1/projects/{project}/versions/{version}"
        meta = client.get(url)
        if not meta.is_success or meta.json()["kind"] not in ("material", "weights"):
            raise HTTPException(404)
        request = client.build_request("GET", url + f"/members/{index}", params={"sha256": sha256})
        response = client.send(request, stream=True)
        if not response.is_success:
            response.close()
            raise HTTPException(response.status_code)
        return StreamingResponse(
            response.iter_bytes(),
            media_type="application/octet-stream",
            headers={"Content-Disposition": 'attachment; filename="member.bin"'},
            background=BackgroundTask(response.close),
        )
