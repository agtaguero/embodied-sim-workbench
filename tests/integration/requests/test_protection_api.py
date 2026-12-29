from contracts.api.protection import Protection

from .test_versions import upload


def test_project_protection_receipts_and_permissions(site):
    for token in ("other", "worker"):
        site.call("GET", "protection", who=token, code=403)
    site.call("GET", "protection", who="unknown", code=401)
    site.call("PUT", "uploads/asset", upload(b"material"))
    site.stage("asset", b"material")
    ref = site.call("POST", "uploads/asset/commit")
    data = Protection.model_validate(site.call("GET", "protection", who="reader"))
    assert len(data.versions) == 1
    item = data.versions[0]
    assert item.version_id == "asset" and item.sha256 == ref["sha256"]
    assert item.state == "pending" and item.checked_at is None
    assert not site.call("GET", "protection", who="other", project=site.project + "2")["versions"]
    with site.db.session() as db:
        db.execute(
            """INSERT INTO protection_checks
               (project,version_id,epoch,sha256,point,checked_at)
               SELECT project,id,protection_epoch,sha256,'daily',now()
               FROM versions WHERE project=%s AND id='asset'""",
            (site.project,),
        )
    latest = site.call("GET", "protection")["versions"][0]
    assert latest["state"] == "protected" and latest["checked_at"]
    with site.db.session() as db:
        db.execute(
            "UPDATE protection_checks SET reason='missing object' WHERE project=%s", (site.project,)
        )
    latest = site.call("GET", "protection")["versions"][0]
    assert latest["state"] == "incomplete" and latest["reason"] == "missing object"
    for enabled, state in (("false", "unprotected"), ("true", "pending")):
        site.call(
            "PUT", "versions/asset/protection?sha256=" + ref["sha256"] + "&enabled=" + enabled
        )
        assert site.call("GET", "protection")["versions"][0]["state"] == state
