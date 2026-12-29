"""Pin an already exercised candidate without weakening the normal release gates."""

import json

import pytest

from tools.delivery import automatic
from tools.delivery.build import inputs

REVISION = "d" * 40


@pytest.fixture
def site(tmp_path, monkeypatch):
    directory = tmp_path / "deploy/images"
    directory.mkdir(parents=True)
    for name in ("roles.hcl", "Dockerfile.role"):
        (directory / name).write_text("recipe")
    (directory / "roles.json").write_text('{"control":["api.py"]}')
    (tmp_path / "api.py").write_text("tested version")
    config = dict(
        records=str(tmp_path / "records"),
        bases={"control": "base"},
        capacity={"root": str(tmp_path), "volumes": {}},
        registry={"candidate": {"host": "staging"}},
        work=str(tmp_path),
    )
    path = tmp_path / "site.json"
    path.write_text(json.dumps(config))
    delivery = automatic.Delivery(path)
    delivery.store.initialize()
    delivery.job = dict(source=REVISION)
    versions = {"buildx": "v1"}
    body = dict(
        target="control",
        source="a" * 40,
        platform="linux/amd64",
        tools=versions,
        image="staging/control@sha256:" + "1" * 64,
        config="sha256:" + "2" * 64,
        inputs=inputs(tmp_path, "control", ["api.py"], "base", versions),
    )
    choice = {"control": delivery.store.record("BuildResult", body)}
    delivery.config["staged_builds"] = {"source": REVISION, "builds": choice}
    monkeypatch.setattr(automatic, "tool_versions", lambda _: versions)
    monkeypatch.setattr(automatic, "build", lambda *args: pytest.fail("unexpected bake"))
    return delivery, choice, body


def test_first_release_and_update_select_exercised_digests(site, tmp_path, monkeypatch):
    delivery, choice, record = site
    checks = []
    monkeypatch.setattr(delivery.registry, "inspect", lambda *args: checks.append(args))
    for previous in (None, {"builds": {"control": "old"}}):
        assert delivery.candidates(tmp_path, previous) == choice
    assert checks == [("candidate", record["image"], record["config"])] * 2
    monkeypatch.setattr(automatic, "build", lambda *args: args[4])
    delivery.job["source"] = "b" * 40
    assert delivery.candidates(tmp_path, {"builds": {"control": "old"}}) == {"control": "old"}


@pytest.mark.parametrize("case", ["source", "role", "base", "tools", "host", "tag", "tree", "lost"])
def test_selected_digests_never_fall_back_to_a_different_bake(site, tmp_path, monkeypatch, case):
    delivery, choice, record = site
    if case == "source":
        delivery.config["staged_builds"]["source"] = "HEAD"
    elif case == "role":
        choice.clear()
    elif case == "base":
        delivery.config["bases"]["control"] = "changed"
    elif case == "tools":
        monkeypatch.setattr(automatic, "tool_versions", lambda _: {"buildx": "v2"})
    elif case in ("host", "tag"):
        image = "staging/control:latest" if case == "tag" else "elsewhere" + record["image"]
        choice["control"] = delivery.store.record("BuildResult", dict(record, image=image))
    elif case == "tree":
        (tmp_path / "api.py").write_text("new")
    else:
        monkeypatch.setattr(
            delivery.registry, "inspect", lambda *args: (_ for _ in ()).throw(ValueError("missing"))
        )
    with pytest.raises(ValueError):
        delivery.candidates(tmp_path, None)
