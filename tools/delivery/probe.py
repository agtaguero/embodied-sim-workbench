"""Check the single-node release on the cluster before reopening the site."""

import argparse
import json
import os
import re
import selectors
import subprocess
from contextlib import contextmanager

from tools.delivery.build import SHA
from workbench.storage.capacity import digest


def owned(obj, owner):
    refs = obj["metadata"]["ownerReferences"]
    meta = owner["metadata"]
    return any(
        ref.get("controller") is True
        and ref["uid"] == meta["uid"]
        and ref["kind"] == owner["kind"]
        and ref["name"] == meta["name"]
        for ref in refs
    )


def same_manifest(image, reported):
    """CRI may return the first local registry alias after a same-node restoration."""
    if not isinstance(reported, str):
        return False
    original, _, expected = image.partition("@")
    actual, _, pin = reported.partition("@")
    if not SHA.fullmatch(expected) or pin != expected:
        return False
    if actual == original:
        return True
    host, _, path = actual.partition("/")
    original_host, _, repository = original.partition("/")
    return bool(
        repository
        and path == repository
        and all(re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]+)?", name) for name in (host, original_host))
    )


def running(component, spec, image, deployment, replicas, pods):
    """Match the only serving pod to this Deployment, including the CRI manifest."""
    status = deployment["status"]
    meta = deployment["metadata"]
    if (
        meta.get("deletionTimestamp")
        or status["observedGeneration"] != meta["generation"]
        or deployment["spec"]["replicas"] != 1
        or any(
            status.get(k) != 1
            for k in ("replicas", "updatedReplicas", "availableReplicas", "readyReplicas")
        )
    ):
        raise ValueError("deployment has not converged")
    live = [p for p in pods if not p["metadata"].get("deletionTimestamp")]
    if len(live) != 1:
        raise ValueError("expected one serving pod")
    pod = live[0]
    if not any(
        owned(pod, replica)
        and owned(replica, deployment)
        and not replica["metadata"].get("deletionTimestamp")
        for replica in replicas
    ):
        raise ValueError("unexpected controller")
    for template in (deployment["spec"]["template"], pod):
        conf = template["spec"]
        [container] = conf["containers"]
        if (
            template["metadata"]["annotations"]["workbench/config"] != spec["revision"]
            or conf.get("automountServiceAccountToken") is not False
            or conf["serviceAccountName"] != spec["account"]
            or container["name"] != component
            or container["image"] != image
            or container["command"] != spec["command"]
            or container.get("args")
            or container.get("env")
            or container.get("envFrom") != [{"secretRef": {"name": spec["secret"]}}]
            or container["securityContext"]["allowPrivilegeEscalation"] is not False
            or container["securityContext"]["capabilities"].get("drop") != ["ALL"]
        ):
            raise ValueError("live deployment differs from approved binding")
    [current] = pod["status"]["containerStatuses"]
    if (
        pod["status"]["phase"] != "Running"
        or current["name"] != component
        or current["ready"] is not True
        or "running" not in current["state"]
        or not same_manifest(image, current.get("imageID"))
    ):
        raise ValueError("image identity or readiness unknown")
    return dict(uid=pod["metadata"]["uid"], image=image, revision=spec["revision"])


def verify(read, name, values, images, runtime):
    if (
        not images
        or not values.get("services")
        or images != values["images"]
        or runtime != values["runtime"]
        or not all(SHA.fullmatch(image.partition("@")[2]) for image in images.values())
    ):
        raise ValueError("different Helm release")
    bindings = read("configmap", name + "-bindings")["data"]
    if (
        json.loads(bindings["images.json"]) != images
        or json.loads(bindings["runtime.json"]) != runtime
        or bindings["qualification"] != values["qualification"]
    ):
        raise ValueError("different cluster configuration")
    report = {}
    for component, spec in values["services"].items():
        resource = name + "-" + component
        image = images["web" if component == "web" else "control"]
        select = ("-l", "app=" + resource)
        report[component] = running(
            component,
            spec,
            image,
            read("deployment", resource),
            read("replicasets", *select)["items"],
            read("pods", *select)["items"],
        )
    return report


@contextmanager
def forward(command, port):
    # Wait for this process to own the socket. An unrelated server must not
    # accidentally answer the smoke test on an already occupied local port.
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as process:
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(process.stdout, selectors.EVENT_READ)
                if not ready.select(20) or not process.stdout.readline().startswith(
                    f"Forwarding from 127.0.0.1:{port} -> "
                ):
                    raise RuntimeError("cannot bind a private web port")
            yield
            if process.poll() is not None:
                raise RuntimeError("lost the selected pod")
        finally:
            process.terminate()
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                process.kill()


def smoke(port, *, template=None):
    import httpx

    with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10) as web:
        page = web.get("/").raise_for_status()
        if "text/html" not in page.headers["content-type"] or 'id="root"' not in page.text:
            raise ValueError("unexpected gateway page")
        trial = web.get("/api/trial").raise_for_status().json()
        runs = web.get("/api/runs").raise_for_status().json()
        if not trial.get("scheduled") or not isinstance(runs, list):
            raise ValueError("gateway cannot read the active site")
        if trial.get("evaluation_only") is True:
            # The catalogue hides profiles until the first activation commits.
            # Verify the mounted binding even when the admission gate is closed.
            if (
                not re.fullmatch("[a-f0-9]{64}", template or "")
                or trial.get("binding") != template
                or not web.get("/api/benchmarks").raise_for_status().json().get("benchmarks")
            ):
                raise ValueError("gateway cannot read the evaluation binding")
        elif not trial.get("work"):
            raise ValueError("gateway cannot read the active site")
        return digest({"page": page.text, "template": trial})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("namespace")
    parser.add_argument("name")
    parser.add_argument("--web-port", type=int)
    args = parser.parse_args()
    prefix = ["kubectl", "--namespace", args.namespace]

    def read(*resource):
        return json.loads(
            subprocess.check_output([*prefix, "get", *resource, "-o", "json"], timeout=20)
        )

    def inspect():
        values = json.loads(
            subprocess.check_output(
                ["helm", "-n", args.namespace, "get", "values", args.name, "-o", "json"], timeout=20
            )
        )
        return verify(
            read,
            args.name,
            values,
            json.loads(os.environ["WB_IMAGES"]),
            json.loads(os.environ["WB_TARGET"]),
        )

    result = inspect()
    evidence = {"services": result}
    if args.web_port is not None:
        if not 1024 <= args.web_port <= 65535:
            raise ValueError("invalid loopback port")
        ports = read("deployment", args.name + "-web")["spec"]["template"]["spec"]["containers"][0]
        remote = ports["readinessProbe"]["tcpSocket"]["port"]
        pods = read("pods", "-l", "app=" + args.name + "-web")["items"]
        [selected] = [
            p["metadata"]["name"] for p in pods if p["metadata"]["uid"] == result["web"]["uid"]
        ]
        with forward(
            [
                *prefix,
                "port-forward",
                "--address",
                "127.0.0.1",
                "pod/" + selected,
                f"{args.web_port}:{remote}",
            ],
            args.web_port,
        ):
            evidence["gateway"] = smoke(
                args.web_port, template=json.loads(os.environ["WB_TARGET"]).get("template")
            )
        if inspect() != result:
            raise ValueError("site changed during smoke test")
    print(json.dumps(dict(passed=True, evidence=evidence)))


if __name__ == "__main__":
    main()
