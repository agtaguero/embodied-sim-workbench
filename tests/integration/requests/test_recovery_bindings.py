"""Small offline site bindings. No service or real execution is attested."""

import json
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from tools.delivery.admission import roles
from tools.recovery import acceptance, rehearsal

pytest_plugins = ["tests.unit.test_trial"]


def test_rehearsal_pins_schema_and_release_dependencies():
    root = Path(rehearsal.__file__).resolve().parents[2]
    files = list((root / "src/workbench/storage").glob("[0-9][0-9][0-9].sql"))
    assert files
    files += [
        root / "tools/delivery" / name
        for name in ("records.py", "release.py", "transaction.py", "admission.py", "build.py")
    ]
    pins = rehearsal.software()
    for path in files:
        key = path.relative_to(root).as_posix()
        assert pins[key] == sha256(path.read_bytes()).hexdigest()


def moved(site):
    images = {k: v.replace("localhost/", "isolated/") for k, v in site.inputs.images.items()}
    bundle = site.inputs.model_copy(
        update=dict(namespace="target", account="other", node="new", images=images)
    )
    return site.model_copy(update=dict(root="/restored", control_url="https://new", inputs=bundle))


def values(site):
    return dict(
        runtime=dict(template=site.digest()),
        images=dict(roles(site), control="localhost/control@sha256:" + "a" * 64),
        services=dict(api=dict(revision="v1", mounts=[], volumes=[])),
    )


def observe(site, slot="rollback"):
    row = values(site)
    image = row["images"]["control"]
    pod = dict(
        component="api",
        uid="pod",
        image=image,
        image_id=image,
        namespace="target",
        revision="v1",
        trial_sha256=site.digest(),
    )
    return dict(slot=slot, schema="restored-release/1", values=row, pods=[pod])


@pytest.fixture
def bindings(trial):
    active = trial.model_copy(update=dict(packaged=True))
    images = dict(trial.inputs.images, data="localhost/data@sha256:" + "2" * 64)
    old = active.model_copy(
        update=dict(inputs=active.inputs.model_copy(update=dict(images=images)))
    )

    def release(site):
        return dict(
            body=dict(
                values=values(site),
                builds=dict(control="build"),
                target=dict(namespace=site.inputs.namespace),
            )
        )

    index = dict(
        state=dict(active="a", rollback="b"),
        releases=dict(
            a=release(active),
            b=release(old),
            build=dict(body=dict(config="sha256:" + "a" * 64)),
        ),
        trial=active.model_dump(mode="json"),
        rollback_trial=old.model_dump(mode="json"),
    )
    return index, active, old


def test_rollback_bound_to_own_template(bindings):
    index, active, old = bindings
    current = moved(active)
    pin = moved(old).digest()
    changed = moved(old).model_copy(update=dict(minimum_mib=20000))
    for candidate, error in (
        (old, "inconsistent rollback image"),
        (current, "restoration cannot change"),
        (changed, "runtime or component"),
    ):
        with pytest.raises(ValueError, match=error):
            acceptance.release(index, "rollback", observe(candidate), current, rollback_pin=pin)
    with pytest.raises(ValueError, match="rollback differs"):
        acceptance.release(
            index, "rollback", observe(moved(old)), current, rollback_pin=old.digest()
        )
    assert acceptance.release(
        index, "rollback", observe(moved(old)), current, rollback_pin=pin
    ) == {"api": "pod"}


def test_rollback_rejects_conflicting_registry_and_missing_archive(bindings):
    index, active, old = bindings
    observation = observe(moved(old))
    observation["values"]["images"]["worker-policy-pi05"] = roles(old)["worker-policy-pi05"]
    with pytest.raises(ValueError, match="inconsistent rollback image"):
        acceptance.release(
            index, "rollback", observation, moved(active), rollback_pin=moved(old).digest()
        )
    del index["rollback_trial"]
    with pytest.raises(ValueError, match="rollback"):
        acceptance.release(index, "rollback", observe(old), moved(active))


def test_shared_template_legacy_archive(bindings):
    index, active, _ = bindings
    index["state"]["rollback"] = "a"
    del index["rollback_trial"]
    target = moved(active)
    for slot in ("active", "rollback", "restarted"):
        legacy = observe(target, slot)
        del legacy["pods"][0]["trial_sha256"]
        assert acceptance.release(index, slot, legacy, target) == {"api": "pod"}


def test_exercise_pin_rejects_changed_rollback_file_and_observation(bindings, tmp_path):
    index, active, old = bindings
    installed = moved(old)
    pin = installed.digest()
    changed = installed.model_copy(
        update=dict(
            inputs=installed.inputs.model_copy(
                update=dict(images=dict(installed.inputs.images, data=old.inputs.images["data"]))
            )
        )
    )
    (tmp_path / "trial.json").write_bytes(moved(active).canonical_bytes())
    path = tmp_path / "rollback-trial.json"
    path.write_bytes(changed.canonical_bytes())
    observation = observe(changed)
    assert observation["values"]["runtime"]["template"] == changed.digest() != pin
    for missing_or_original in (None, pin):
        with pytest.raises(ValueError, match="exercised rollback"):
            acceptance.exercised_templates(index, tmp_path, missing_or_original)
    with pytest.raises(ValueError, match="rollback differs"):
        acceptance.release(index, "rollback", observation, moved(active), rollback_pin=pin)
    path.write_bytes(installed.canonical_bytes())
    assert acceptance.exercised_templates(index, tmp_path, pin) == moved(active)
    indirect = tmp_path / "indirect"
    indirect.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="unsafe"):
        acceptance.exercised_templates(index, indirect, pin)
    path.rename(tmp_path / "preserved")
    path.symlink_to(tmp_path / "preserved")
    with pytest.raises(ValueError, match="unsafe"):
        acceptance.exercised_templates(index, tmp_path, pin)


def deployment(site, locations):
    row = values(site)
    items = []
    for component, location in locations.items():
        volumes = [dict(name="settings", hostPath=dict(path=str(location), type="Directory"))]
        mounts = [dict(name="settings", mountPath="/config", readOnly=True)]
        service = dict(
            account="operator",
            command=["serve"],
            revision="v1",
            secret="ref",
            volumes=volumes,
            mounts=mounts,
        )
        row["services"][component] = service
        container = dict(
            name=component,
            command=service["command"],
            image=row["images"]["control"],
            envFrom=[dict(secretRef=dict(name="ref"))],
            volumeMounts=mounts,
        )
        items.append(
            dict(
                metadata=dict(
                    namespace=site.inputs.namespace,
                    uid=component,
                    labels=dict(app="test-" + component),
                    annotations={"workbench/config": "v1"},
                ),
                spec=dict(
                    serviceAccountName="operator",
                    containers=[container],
                    volumes=volumes,
                    automountServiceAccountToken=False,
                ),
                status=dict(
                    phase="Running",
                    containerStatuses=[
                        dict(name=component, ready=True, imageID=container["image"])
                    ],
                ),
            )
        )
    return row, dict(items=items)


def test_observe_mounted_trials(bindings, tmp_path):
    _, active, old = bindings
    current = tmp_path / "current"
    previous = tmp_path / "previous"
    for path, site in ((current, active), (previous, old)):
        path.mkdir()
        (path / "trial.json").write_bytes(moved(site).canonical_bytes())
    for component in ("api", "scheduler"):
        locations = dict(api=previous, scheduler=previous)
        locations[component] = current
        row, pods = deployment(moved(old), locations)
        with pytest.raises(ValueError, match="mounted trial"):
            acceptance.observe(tmp_path, "rollback", row, pods, config_dirs=(current, previous))
    row, pods = deployment(moved(old), dict(api=previous, scheduler=previous))
    with pytest.raises(ValueError, match="approved"):
        acceptance.observe(tmp_path, "rollback", row, pods, config_dirs=(current,))
    mount = pods["items"][0]["spec"]["containers"][0]["volumeMounts"][0]
    mount["readOnly"] = False
    with pytest.raises(ValueError, match="config"):
        acceptance.observe(tmp_path, "rollback", row, pods, config_dirs=(previous,))
    mount["readOnly"] = True
    for field in ("subPath", "subPathExpr"):
        mount[field] = "other"
        with pytest.raises(ValueError, match="config"):
            acceptance.observe(tmp_path, "rollback", row, pods, config_dirs=(previous,))
        del mount[field]
    acceptance.observe(tmp_path, "rollback", row, pods, config_dirs=(previous,))
    captured = json.loads((tmp_path / "rollback.json").read_bytes())["pods"]
    assert [p["trial_sha256"] for p in captured] == [moved(old).digest()] * 2


def test_replay_rejects_reusing_active_config_for_rollback(bindings, tmp_path):
    index, active, old = bindings
    index["scope"] = "site"
    location = tmp_path / "shared"
    location.mkdir()
    shared = dict(api=location, scheduler=location)
    for key, site in (("a", active), ("b", old)):
        index["releases"][key]["body"]["values"], _ = deployment(site, shared)
    for slot, site in (("active", active), ("restarted", active), ("rollback", old)):
        placed = moved(site)
        (location / "trial.json").write_bytes(placed.canonical_bytes())
        row, pods = deployment(placed, shared)
        for pod in pods["items"]:
            pod["metadata"]["uid"] += slot
        acceptance.observe(tmp_path, slot, row, pods, config_dirs=(location,))
    pin = moved(old).digest()
    with pytest.raises(ValueError, match="independent configuration directories"):
        acceptance.evaluate(index, tmp_path, "test", moved(active), rollback_pin=pin)
    backup = json.loads((tmp_path / "rollback.json").read_bytes())
    del backup["pods"][1]["trial_sha256"]
    with pytest.raises(ValueError, match="mounted trial observation"):
        acceptance.release(index, "rollback", backup, moved(active), rollback_pin=pin)


def test_observe_cli_reads_only_the_mounted_template(bindings, tmp_path, monkeypatch):
    from tools.recovery import __main__ as cli

    _, active, _ = bindings
    site = moved(active)
    locations = {}
    for component in ("api", "scheduler"):
        config = tmp_path / component
        config.mkdir()
        (config / "trial.json").write_bytes(site.canonical_bytes())
        (config / "other.json").write_text("private-data")
        locations[component] = config
    row, pods = deployment(site, locations)
    for item in pods["items"]:
        spec = item["spec"]
        spec["volumes"].append(dict(name="code", configMap=dict(name="overlay")))
        for filename in ("a.py", "b.py"):
            spec["containers"][0]["volumeMounts"].append(
                dict(name="code", mountPath="/code/" + filename, subPath=filename, readOnly=True)
            )
    root = tmp_path / "proof"
    root.mkdir(mode=0o700)
    values_path = tmp_path / "values.json"
    pods_path = tmp_path / "pods.json"
    values_path.write_text(json.dumps(row))
    pods_path.write_text(json.dumps(pods))
    argv = [
        "recovery",
        "observe",
        "--evidence",
        str(root),
        "--slot",
        "active",
        "--values",
        str(values_path),
        "--pods",
        str(pods_path),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(ValueError, match="approved"):
        cli.main()
    for folder in locations.values():
        argv.extend(["--config-dir", str(folder)])
    assert cli.main()["slot"] == "active"
    report = (root / "active.json").read_text()
    assert "private-data" not in report
    assert "minimum_mib" not in report
    assert acceptance.normalized(row) == acceptance.normalized(json.loads(report)["values"])
