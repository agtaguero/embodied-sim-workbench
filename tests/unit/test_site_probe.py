import json
from copy import deepcopy

import pytest

from tools.delivery.probe import verify


def resource(name, uid, kind, parent=None, **extra):
    meta = dict(name=name, uid=uid)
    if parent is not None:
        owner = parent["metadata"]
        meta["ownerReferences"] = [
            dict(uid=owner["uid"], name=owner["name"], kind=parent["kind"], controller=True)
        ]
    return dict(metadata=meta, kind=kind, **extra)


def sample():
    image = "site/web@sha256:" + "1" * 64
    values = dict(
        images=dict(web=image),
        qualification="check",
        runtime=dict(template="binding"),
        services=dict(
            web=dict(command=["server"], account="site-web", secret="web", revision="v1")
        ),
    )
    template = dict(
        metadata=dict(annotations={"workbench/config": "v1"}),
        spec=dict(
            automountServiceAccountToken=False,
            serviceAccountName="site-web",
            containers=[
                dict(
                    name="web",
                    image=image,
                    command=["server"],
                    envFrom=[dict(secretRef=dict(name="web"))],
                    securityContext=dict(
                        allowPrivilegeEscalation=False, capabilities=dict(drop=["ALL"])
                    ),
                )
            ],
        ),
    )
    deployment = resource(
        "site-web",
        "deploy",
        "Deployment",
        spec=dict(replicas=1, template=deepcopy(template)),
        status=dict(
            observedGeneration=3,
            replicas=1,
            updatedReplicas=1,
            availableReplicas=1,
            readyReplicas=1,
        ),
    )
    deployment["metadata"]["generation"] = 3
    replica = resource("site-web-a", "replica", "ReplicaSet", deployment)
    pod = resource(
        "site-web-a-01",
        "one",
        "Pod",
        replica,
        spec=template["spec"],
        status=dict(
            phase="Running",
            containerStatuses=[dict(name="web", state={"running": {}}, ready=True, imageID=image)],
        ),
    )
    pod["metadata"].update(template["metadata"])
    state = {
        ("configmap", "site-bindings"): {
            "data": {
                "images.json": json.dumps(values["images"]),
                "runtime.json": json.dumps(values["runtime"]),
                "qualification": "check",
            }
        },
        ("deployment", "site-web"): deployment,
        ("replicasets", "-l", "app=site-web"): {"items": [replica]},
        ("pods", "-l", "app=site-web"): {"items": [pod]},
    }

    def check():
        return verify(lambda *a: state[a], "site", values, values["images"], values["runtime"])

    return state, pod, check


def test_probe_ignores_only_terminating_old_pod():
    state, pod, check = sample()
    state["pods", "-l", "app=site-web"]["items"].append({"metadata": {"deletionTimestamp": "past"}})
    assert check()["web"] == dict(
        uid="one", revision="v1", image=pod["spec"]["containers"][0]["image"]
    )


@pytest.mark.parametrize(
    "fault",
    [
        "command",
        "generation",
        "qualification",
        "restart",
        "controller",
        "image",
        "duplicate",
        "role",
    ],
)
def test_probe_rejects_stale_or_unhealthy_releases(fault):
    state, pod, check = sample()
    if fault == "command":
        pod["spec"]["containers"][0]["command"] = ["other"]
    elif fault == "generation":
        state["deployment", "site-web"]["status"]["observedGeneration"] = 2
    elif fault == "qualification":
        state["configmap", "site-bindings"]["data"]["qualification"] = "stale"
    elif fault == "restart":
        pod["status"]["containerStatuses"][0]["state"] = {"waiting": {}}
    elif fault == "controller":
        pod["metadata"]["ownerReferences"][0]["uid"] = "old"
    elif fault == "image":
        pod["status"]["containerStatuses"][0]["imageID"] = "other"
    elif fault == "role":
        pod["spec"]["serviceAccountName"] = "scheduler"
    else:
        state["pods", "-l", "app=site-web"]["items"].append(deepcopy(pod))
    with pytest.raises(ValueError):
        check()


def test_same_node_restore_accepts_cri_alias_only_for_the_approved_manifest():
    state, pod, check = sample()
    expected = pod["spec"]["containers"][0]["image"]
    previous = expected.replace("site/", "127.0.0.1:19542/")
    pod["status"]["containerStatuses"][0]["imageID"] = previous
    assert check()["web"]["image"] == expected
    for owner in (pod, state["deployment", "site-web"]["spec"]["template"]):
        owner["spec"]["containers"][0]["image"] = previous
        with pytest.raises(ValueError, match="live deployment"):
            check()
        owner["spec"]["containers"][0]["image"] = expected


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        "",
        "old/web:latest",
        "old/web@sha256:" + "0" * 64,
        "old/wrong@sha256:" + "1" * 64,
        "old/web@sha256:" + "1" * 63,
        "old/web@sha256:" + "1" * 64 + " ",
        "sha256:" + "1" * 64,
        "old@host/web@sha256:" + "1" * 64,
    ],
)
def test_restore_does_not_accept_unbound_image_ids(invalid):
    _, pod, check = sample()
    pod["status"]["containerStatuses"][0]["imageID"] = invalid
    with pytest.raises(ValueError, match="image identity"):
        check()
