"""The API and collector use the same destination as isolated recovery."""

import json
from hashlib import sha256

import pytest

from apps.api import trial


def registry(tmp_path, monkeypatch, doc):
    (tmp_path / "catalog.json").write_text(json.dumps(doc))
    monkeypatch.setattr(trial, "s3", lambda key: key)
    return trial.make_registry(
        None, dict(uploader="upload", publisher="publish"), directory=tmp_path
    )


def test_legacy_catalog_and_nondefault_library(tmp_path, monkeypatch):
    item = dict(
        project="lab",
        root=str(tmp_path),
        asset=dict(
            kind="material",
            manifest=dict(members=[dict(path="data", size=0, sha256=sha256(b"").hexdigest())]),
        ),
    )
    result = registry(
        tmp_path, monkeypatch, {"format": item, "second": dict(item, library="custom")}
    )
    assert set(result.catalog) == {("lab", "trial", "format"), ("lab", "custom", "second")}
    store = result.objects
    assert (store.stage, store.final, store.destination("a/b")) == ("stage", "final", "a/b")


def test_nondefault_store_requires_valid_bound_mapping(tmp_path, monkeypatch):
    mapping = dict(stage="temp-site", final="published-site", prefix="new/location")
    doc = dict(format="workbench-catalog/1", objects=mapping, entries={})
    store = registry(tmp_path, monkeypatch, doc).objects
    assert (store.signer, store.publisher) == ("upload", "publish")
    assert (store.stage, store.final, store.destination("a/b")) == (
        "temp-site",
        "published-site",
        "new/location/a/b",
    )
    for bad in (
        dict(doc, format="unknown"),
        {"entries": {}, "objects": mapping},
        dict(doc, objects={}),
        dict(doc, objects=dict(mapping, prefix="../x")),
        dict(doc, objects=dict(mapping, stage="published-site")),
        dict(doc, objects=dict(mapping, credentials="ref")),
    ):
        with pytest.raises(ValueError):
            registry(tmp_path, monkeypatch, bad)
