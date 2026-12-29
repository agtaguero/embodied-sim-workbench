from hashlib import sha256

import httpx
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from contracts.api import Manifest, Upload
from contracts.artifacts import Member
from workbench.access import Conflict
from workbench.execution.retention import collect
from workbench.storage.objects import PART_SIZE, object_key


def upload(data):
    item = Member(path="file.bin", size=len(data), sha256=sha256(data).hexdigest())
    return Upload(kind="material", manifest=Manifest(members=(item,)))


def test_publish(site):
    assert site.api.get("/openapi.json").status_code == 200
    data = b"example"
    ref = site.call("PUT", "uploads/input", upload(data))
    site.stage("input", data)
    assert site.call("POST", "uploads/input/commit") == ref
    assert site.call("GET", "versions/input/members/0?sha256=" + ref["sha256"]) == data


def age(site, key):
    with site.db.session() as db:
        db.execute(
            """UPDATE versions SET grant_until=now()-interval '1 hour',
                  expires_at=now()-interval '1 hour' WHERE project=%s AND id=%s""",
            (site.project, key),
        )


def test_external_files_rechecked_and_never_copied(site, tmp_path):
    from workbench.storage.content import Entry

    (tmp_path / "one").write_bytes(b"data")
    (tmp_path / "two").write_bytes(b"source")
    manifest = Manifest(members=tuple(Member.measure(tmp_path, name) for name in ("one", "two")))
    entry = Entry(tmp_path, Upload(kind="weights", manifest=manifest))
    site.registry.catalog[site.project, "lib", "fixture"] = entry
    ref = manifest.version("v")
    body = {"library": "lib", "entry": "fixture", "sha256": ref.sha256}
    path = "versions/v/external"
    site.call("PUT", path, body | {"sha256": "0" * 64}, code=409)
    site.call("PUT", path, body | {"entry": "../other"}, code=422)
    site.call("PUT", path, body | {"root": "/tmp"}, code=422)
    site.call("PUT", path, body, project=site.project + "2", who="other", code=409)
    (tmp_path / "two").unlink()
    (tmp_path / "two").symlink_to(tmp_path / "one")
    site.call("PUT", path, body, code=409)
    (tmp_path / "two").unlink()
    (tmp_path / "two").write_bytes(b"source")
    assert site.call("PUT", path, body)["version"] == ref.model_dump()
    read = "versions/v/members/1?sha256=" + ref.sha256
    assert site.call("GET", read, who="reader") == b"source"
    site.call("GET", read, who="other", code=403)
    site.call("PUT", path, body | {"entry": "other"}, code=409)
    for bucket in ("stage", "final"):
        assert not site.objects.publisher.list_objects_v2(
            Bucket=bucket, Prefix=site.project + "/"
        ).get("Contents")
    (tmp_path / "two").write_bytes(b"change")
    site.call("GET", read, code=409)
    assert not site.call("GET", "versions/v")["available"]
    (tmp_path / "two").write_bytes(b"source")
    site.call("GET", read, code=409)
    assert site.call("PUT", path, body)["available"]
    assert site.call("GET", read) == b"source"
    site.call("DELETE", "versions/v")
    assert collect(site.registry, site.project, site.tokens["owner"], "v") == "released"
    assert (tmp_path / "two").read_bytes() == b"source"


@pytest.mark.parametrize("path", ["/abs", "../escape", "a/../b", "./x", r"a\b", "a//b"])
def test_invalid_member_names(site, path):
    body = upload(b"one").model_dump(mode="json")
    body["manifest"]["members"][0]["path"] = path
    site.call("PUT", "uploads/x", body, code=422)


def test_staging_authorization_and_conflicts(site):
    content = b"fixed"
    asset = upload(content)
    path = "uploads/file"
    site.call("PUT", path, asset, who="reader", code=403)
    site.call("PUT", path, asset, who="other", code=403)
    site.call("PUT", path, asset, who="unknown", code=401)
    ref = site.call("PUT", path, asset)
    key = object_key(site.project, "file", asset.manifest.digest(), 0)
    site.call("POST", path + "/members/0", who="editor", code=403)
    site.call("POST", path + "/members/1", code=404)
    site.call("PUT", path, upload(b"changed"), code=409)
    site.call("POST", path + "/commit", code=409)
    read = "versions/file/members/0?sha256="
    site.call("GET", read + ref["sha256"], code=404)
    grant = site.stage("file", b"wrong")
    assert grant["expires_in"] == 300 and "/stage/" in grant["url"]
    assert httpx.put(grant["url"].replace("/stage/", "/final/"), content=content).status_code == 403
    with pytest.raises(ClientError) as err:
        site.objects.signer.put_object(Bucket="final", Key=key, Body=content)
    assert err.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403
    site.call("POST", path + "/commit", code=409)
    assert not site.objects.read(key, asset.manifest.members[0])
    site.stage("file", content)
    assert site.call("POST", path + "/commit") == ref
    assert httpx.put(grant["url"], content=b"later").status_code == 200
    site.call("POST", path + "/members/0", code=409)
    assert site.call("POST", path + "/commit") == ref
    site.call("GET", read + "0" * 64, code=409)
    site.call("GET", read + ref["sha256"], who="other", code=403)
    site.call("GET", read + ref["sha256"], who="other", project=site.project + "2", code=404)
    assert site.call("GET", read + ref["sha256"], who="reader") == content


def test_protection_and_retry_after_delete_response_loss(site, monkeypatch):
    asset = upload(b"original")
    site.call("PUT", "uploads/file", asset)
    site.stage("file", b"original")
    site.call("POST", "uploads/file/commit")
    site.call("DELETE", "versions/file", who="editor", code=403)
    site.call("PUT", "versions/file/protection?enabled=true")
    site.call("DELETE", "versions/file")

    def release():
        return collect(site.registry, site.project, site.tokens["owner"], "file")

    with pytest.raises(Conflict, match="grace"):
        release()
    age(site, "file")
    with pytest.raises(Conflict, match="retained"):
        release()
    site.call("PUT", "versions/file/protection?enabled=false")
    original = site.objects.publisher.delete_object

    def lost(**kwargs):
        original(**kwargs)
        raise EndpointConnectionError(endpoint_url="lost response")

    with monkeypatch.context() as patch:
        patch.setattr(site.objects.publisher, "delete_object", lost)
        with pytest.raises(EndpointConnectionError):
            release()
    assert site.call("GET", "versions/file")["state"] == "deleting"
    site.call("PUT", "versions/file/protection?enabled=true", code=409)
    assert release() == release() == "released"
    assert not site.call("GET", "versions/file")["available"]
    site.call("PUT", "uploads/file", upload(b"different"), code=409)
    for bucket in ("stage", "final"):
        assert not site.objects.publisher.list_objects_v2(
            Bucket=bucket, Prefix=site.project + "/"
        ).get("Contents")


@pytest.mark.parametrize("retry", ["same", "changed", "truncated", "unsaved", "abandon"])
def test_interrupted_multipart(site, monkeypatch, retry):
    data = b"y" * PART_SIZE + b"second"
    asset = upload(data)
    site.call("PUT", "uploads/large", asset)
    grant = site.stage("large", data)
    key = object_key(site.project, "large", asset.manifest.digest(), 0)
    publisher = site.objects.publisher
    original = publisher.upload_part
    numbers = []

    def stop(**kwargs):
        numbers.append(kwargs["PartNumber"])
        if len(numbers) == 2:
            if retry == "unsaved":
                original(**kwargs)
            raise EndpointConnectionError(endpoint_url="interrupted")
        return original(**kwargs)

    monkeypatch.setattr(publisher, "upload_part", stop)
    commit = "uploads/large/commit"
    site.call("POST", commit, code=503)
    with site.db.session() as db:
        assert db.execute("SELECT part_no FROM parts WHERE object_key=%s", (key,)).fetchall() == [
            {"part_no": 1}
        ]
    assert not site.objects.read(key, asset.manifest.members[0])
    if retry == "abandon":

        def discard(force):
            return collect(
                site.registry, site.project, site.tokens["owner"], "large", discard=force
            )

        with pytest.raises(Conflict):
            discard(True)
        age(site, "large")
        with pytest.raises(Conflict):
            discard(False)
        assert discard(True) == discard(True) == "discarded"
        site.call("POST", commit, code=409)
        assert not publisher.list_objects_v2(Bucket="stage", Prefix=key).get("Contents")
    elif retry == "same":
        site.call("POST", commit)
        assert numbers == [1, 2, 2]
        with site.db.session() as db:
            assert not db.execute("SELECT 1 FROM transfers WHERE object_key=%s", (key,)).fetchone()
        assert site.objects.read(key, asset.manifest.members[0])
    else:
        if retry == "truncated":
            site.objects.signer.put_object(Bucket="stage", Key=key, Body=b"short")
        if retry == "changed":
            response = httpx.put(grant["url"], content=b"z" + data[1:], timeout=20)
            assert response.status_code == 200
        site.call("POST", commit, code=409)
        assert not site.objects.read(key, asset.manifest.members[0])
        with site.db.session() as db:
            assert not db.execute("SELECT 1 FROM transfers WHERE object_key=%s", (key,)).fetchone()
    assert not publisher.list_multipart_uploads(Bucket="final", Prefix=key).get("Uploads")


def test_conflicting_final_object_never_overwritten(site, monkeypatch):
    asset = upload(b"original")
    key = object_key(site.project, "doc", asset.manifest.digest(), 0)
    site.call("PUT", "uploads/doc", asset)
    site.stage("doc", b"original")
    publisher = site.objects.publisher
    original = publisher.put_object

    def race(**kwargs):
        assert kwargs["IfNoneMatch"] == "*"
        original(Bucket="final", Key=key, Body=b"existing")
        return original(**kwargs)

    monkeypatch.setattr(publisher, "put_object", race)
    for _ in range(2):
        site.call("POST", "uploads/doc/commit", code=409)
    assert publisher.get_object(Bucket="final", Key=key)["Body"].read() == b"existing"
    site.call("GET", "versions/doc", code=404)


@pytest.mark.parametrize("revoke", ["membership", "identity"])
def test_revoked_during_publication(site, monkeypatch, revoke):
    from workbench.storage.objects import Objects

    site.call("PUT", "uploads/resource", upload(b"payload"), who="editor")
    site.stage("resource", b"payload", who="editor")
    publish = Objects.publish

    def withdraw(*args):
        publish(*args)
        if revoke == "membership":
            with site.db.session() as db:
                db.execute(
                    "DELETE FROM project_members WHERE project=%s AND subject='carol'",
                    (site.project,),
                )
        else:
            site.tokens["editor"] = site.tokens["owner"]

    monkeypatch.setattr(Objects, "publish", withdraw)
    site.call(
        "POST", "uploads/resource/commit", who="editor", code=403 if revoke == "membership" else 401
    )
    site.call("GET", "versions/resource", code=404)
    site.call("POST", "uploads/resource/commit", code=403)


def test_registered_staging_cleanup_is_independent(site):
    data = b"published"
    ref = site.call("PUT", "uploads/retained", upload(data))
    site.stage("retained", data)
    site.call("POST", "uploads/retained/commit")
    age(site, "retained")
    for _ in range(2):
        assert collect(site.registry, site.project, site.tokens["owner"], "retained") == "ready"
    assert not site.objects.publisher.list_objects_v2(
        Bucket="stage", Prefix=site.project + "/"
    ).get("Contents")
    assert site.call("GET", "versions/retained/members/0?sha256=" + ref["sha256"]) == data
