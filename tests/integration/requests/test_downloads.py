"""Verified byte ranges through both public download routes."""

import asyncio
from hashlib import sha256
from tempfile import SpooledTemporaryFile

import httpx
import pytest
from fastapi.testclient import TestClient

from apps import api
from apps.web.gateway import gateway
from contracts.api import Manifest, Upload
from contracts.artifacts import Member
from workbench.storage.content import BLOCK, Entry
from workbench.storage.objects import Objects, object_key

from .test_assets import publish
from .test_runs import submission
from .test_versions import upload

ORIGIN = "http://127.0.0.1:8111"


def browser(site, tmp_path):
    site.api.app.get("/trial")(lambda: {"project": site.project})
    site.api.headers["Authorization"] = "Bearer reader"
    return TestClient(gateway(site.api, ORIGIN, tmp_path, tmp_path, "testclient"), base_url=ORIGIN)


def test_seek_across_blocks_stages_only_requested_bytes(site, running, tmp_path, monkeypatch):
    data = b"a" * (BLOCK - 2) + b"seek" + b"b" * BLOCK
    batch = submission(running, data=data)
    clip = batch.attachments[0].model_copy(update={"path": "clip.mp4"})
    batch = batch.model_copy(update={"attachments": (clip,)})
    ref = site.call("PUT", "batches/clip", batch, who="worker")
    site.stage("clip", data, who="worker")
    site.call("POST", "uploads/clip/commit", who="worker")
    url = "/api/versions/clip/members/0?sha256=" + ref["sha256"]
    spools = []

    class Tracked(SpooledTemporaryFile):
        stored = 0

        def write(self, block):
            self.stored += len(block)
            return super().write(block)

    def track(**kwargs):
        spools.append(Tracked(**kwargs))
        return spools[-1]

    monkeypatch.setattr(api, "SpooledTemporaryFile", track)
    with browser(site, tmp_path) as web:
        selector = f"bytes={BLOCK - 2}-{BLOCK + 1}"
        response = web.get(url, headers={"Range": selector, "If-Range": f'"{clip.sha256}"'})
        assert response.status_code == 206 and response.content == b"seek"
        assert response.headers["content-type"] == "video/mp4"
        assert response.headers["accept-ranges"] == "bytes"
        assert response.headers["content-range"] == f"bytes {BLOCK - 2}-{BLOCK + 1}/{len(data)}"
        assert response.headers["content-length"] == "4"
        assert spools[-1].closed and spools[-1].stored == 4
        response = web.get(url, headers={"Range": selector, "If-Range": '"old"'})
        assert response.status_code == 200 and response.content == data
        assert response.headers["etag"] == f'"{clip.sha256}"'
        assert "content-range" not in response.headers
        assert spools[-1].closed and spools[-1].stored == len(data)
        assert web.get(url.replace(ref["sha256"], "0" * 64)).status_code == 404
        assert web.get(url.replace("versions", "assets")).status_code == 404


def test_material_ranges_boundaries_and_corruption_outside_requested_window(site, tmp_path):
    data = b"abcdef"
    ref = publish(site, "file", data)
    url = "/api/assets/file/members/0?sha256=" + ref["sha256"]
    with browser(site, tmp_path) as web:
        for value, start, stop in [
            ("0-0", 0, 1),
            ("3-", 3, 6),
            ("-2", 4, 6),
            ("-9", 0, 6),
            ("1-100", 1, 6),
        ]:
            response = web.get(url, headers={"Range": "bytes=" + value})
            assert response.status_code == 206 and response.content == data[start:stop]
            assert response.headers["content-range"] == f"bytes {start}-{stop - 1}/6"
            assert int(response.headers["content-length"]) == stop - start
            assert "attachment" in response.headers["content-disposition"]
        for value in ("6-", "2-1", "-0", "-", "0-0,2-3", "a-2", "9" * 5000 + "-"):
            response = web.get(url, headers={"Range": "bytes=" + value})
            assert response.status_code == 416 and response.headers["content-range"] == "bytes */6"
        assert web.get(url, headers={"Range": "other=0-0"}).content == data
        duplicate = web.get(url, headers=[("Range", "bytes=0-0"), ("Range", "bytes=2-2")])
        assert duplicate.status_code == 416
        assert web.get(url, headers={"Range": b"bytes=\xff-"}).status_code == 416
        assert web.get(url.replace("assets", "versions")).status_code == 404
        key = object_key(site.project, "file", upload(data).manifest.digest(), 0)
        site.objects.publisher.put_object(Bucket=site.objects.final, Key=key, Body=b"abcdeX")
        assert web.get(url, headers={"Range": "bytes=0-1"}).status_code == 409
        assert not site.call("GET", "versions/file")["available"]


def test_external_ranges_and_empty_member_require_a_valid_version(site, tmp_path):
    (tmp_path / "empty").write_bytes(b"")
    (tmp_path / "model").write_bytes(b"model")
    manifest = Manifest(members=tuple(Member.measure(tmp_path, f) for f in ("empty", "model")))
    site.registry.catalog[site.project, "lib", "entry"] = Entry(
        tmp_path, Upload(kind="weights", manifest=manifest)
    )
    digest = manifest.version("v").sha256
    site.call("PUT", "versions/v/external", dict(library="lib", entry="entry", sha256=digest))
    url = f"/v1/projects/{site.project}/versions/v/members/"
    headers = {"Authorization": "Bearer reader", "Range": "bytes=-1"}
    empty = site.api.get(url + "0?sha256=" + digest, headers=headers)
    assert empty.status_code == 416 and empty.headers["content-range"] == "bytes */0"
    assert site.call("GET", "versions/v/members/0?sha256=" + digest) == b""
    path = url + "1?sha256=" + digest
    assert site.api.get(path, headers=headers).content == b"l"
    assert site.api.get(path, headers={"Range": "bytes=-1"}).status_code == 403
    denied = site.api.get(path, headers={**headers, "Authorization": "Bearer other"})
    assert denied.status_code == 403 and "content-range" not in denied.headers
    assert site.api.get(path.replace(digest, "0" * 64), headers=headers).status_code == 409
    (tmp_path / "model").write_bytes(b"Xodel")
    assert site.api.get(path, headers=headers).status_code == 409


def test_range_rechecks_identity_after_verification(site, monkeypatch):
    ref = publish(site, "data", b"example")
    previous = Objects.read

    def expire(*args):
        result = previous(*args)
        site.tokens.pop("reader")
        return result

    monkeypatch.setattr(Objects, "read", expire)
    response = site.api.get(
        f"/v1/projects/{site.project}/versions/data/members/0?sha256={ref['sha256']}",
        headers={"Authorization": "Bearer reader", "Range": "bytes=1-2"},
    )
    assert response.status_code == 401 and "content-range" not in response.headers


@pytest.mark.parametrize("fault", ["disconnect", "upstream"])
def test_gateway_releases_upstream_after_failed_stream(tmp_path, fault):
    class Body(httpx.SyncByteStream):
        closed = False
        blocks = 0

        def __iter__(self):
            for _ in range(32):
                self.blocks += 1
                yield b"x" * BLOCK
                if fault == "upstream":
                    raise httpx.ReadError("interrupted")

        def close(self):
            self.closed = True

    body = Body()
    digest = sha256(b"attachment").hexdigest()

    def handle(request):
        if request.url.path == "/trial":
            return httpx.Response(200, json={"project": "lab"})
        if request.url.path.endswith("/versions/report"):
            return httpx.Response(
                200,
                json=dict(
                    kind="result",
                    available=True,
                    version=dict(sha256=digest),
                    manifest=dict(members=[dict(path="demo.hdf5", size=32 * BLOCK)]),
                ),
            )
        return httpx.Response(200, stream=body, headers={"Content-Length": str(32 * BLOCK)})

    async def interrupted(app):
        done = asyncio.Event()
        scope = dict(
            type="http",
            asgi=dict(version="3.0", spec_version="2.4"),
            method="GET",
            path="/api/versions/report/members/0",
            query_string=f"sha256={digest}".encode(),
            client=("testclient", 1),
            headers=[(b"host", b"127.0.0.1:8111")],
        )

        disconnected = done if fault == "disconnect" else asyncio.Event()

        async def receive():
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message.get("body"):
                assert len(message["body"]) <= 64 * 1024
                done.set()

        if fault == "upstream":
            # The response has already started, so Starlette must abort it.
            with pytest.raises(RuntimeError, match="response already started") as error:
                await app(scope, receive, send)
            assert isinstance(error.value.__cause__, httpx.ReadError)
        else:
            await asyncio.wait_for(app(scope, receive, send), timeout=5)
        assert done.is_set()

    with httpx.Client(transport=httpx.MockTransport(handle), base_url="http://test") as client:
        asyncio.run(interrupted(gateway(client, ORIGIN, tmp_path, tmp_path, "testclient")))
        assert body.closed and 0 < body.blocks < 32
