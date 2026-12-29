"""Project-pinned library gateway. Object grants stay within this process."""

from contextlib import ExitStack
from hashlib import sha256 as checksum
from typing import Annotated, Literal

import httpx
from fastapi import Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from apps.streaming import MemberResponse
from contracts import Id, Sha256


def length(request):
    value = request.headers.get("content-length", "")
    if not value.isdecimal() or len(value) > 16:
        raise HTTPException(411)
    return int(value)


def lifetime():
    # A request-scoped dependency closes on send errors and disconnection too.
    with ExitStack() as stack:
        yield stack


Transfers = Annotated[ExitStack, Depends(lifetime)]


def stream_member(client, path, digest, request, stack, *, media=None):
    headers = {"Accept-Encoding": "identity"}
    for name in ("range", "if-range"):
        if name in request.headers:
            headers[name] = ",".join(request.headers.getlist(name)).encode("latin-1")
    # The API verifies the complete member before sending the first byte.
    source = stack.enter_context(
        client.stream(
            "GET",
            path,
            params={"sha256": digest},
            headers=headers,
            timeout=httpx.Timeout(60, read=1800),
        )
    )
    fields = {
        name: source.headers[name]
        for name in ("Accept-Ranges", "Content-Range", "ETag")
        if name in source.headers
    }
    if source.status_code not in (200, 206):
        raise HTTPException(source.status_code, headers=fields)
    if "Content-Length" in source.headers:
        fields["Content-Length"] = source.headers["Content-Length"]
    if media is None:
        fields["Content-Disposition"] = 'attachment; filename="member.bin"'
    return MemberResponse(
        source.iter_bytes(64 * 1024),
        status_code=source.status_code,
        headers=fields,
        media_type=media or "application/octet-stream",
    )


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
    def download(version: Id, index: int, sha256: Sha256, request: Request, stack: Transfers):
        url = f"/v1/projects/{project}/versions/{version}"
        meta = client.get(url)
        if not meta.is_success or meta.json()["kind"] not in ("material", "weights"):
            raise HTTPException(404)
        return stream_member(client, url + f"/members/{index}", sha256, request, stack)
