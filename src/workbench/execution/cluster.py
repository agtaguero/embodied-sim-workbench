"""Namespace-scoped Kubernetes API access. API and dispatcher use separate identities."""

import ssl
from pathlib import Path

import httpx

from workbench.access import Pod

AUDIENCE = "workbench"


def client(server, credentials: Path):
    return httpx.Client(
        base_url=server,
        verify=ssl.create_default_context(cafile=str(credentials / "kube.crt")),
        trust_env=False,
        event_hooks={
            "request": [
                lambda r: r.headers.update(
                    {"Authorization": "Bearer " + (credentials / "token").read_text().strip()}
                )
            ]
        },
        timeout=15,
    )


def review(kube, token, namespace, account):
    response = kube.post(
        "/apis/authentication.k8s.io/v1/tokenreviews",
        json={
            "apiVersion": "authentication.k8s.io/v1",
            "kind": "TokenReview",
            "spec": {"token": token, "audiences": [AUDIENCE]},
        },
    )
    response.raise_for_status()
    status = response.json()["status"]
    user = status.get("user", {})
    ids = user.get("extra", {}).get("authentication.kubernetes.io/pod-uid", [])
    if (
        status.get("authenticated") is True
        and AUDIENCE in status.get("audiences", [])
        and user.get("username") == f"system:serviceaccount:{namespace}:{account}"
        and len(ids) == 1
        and ids[0]
    ):
        return Pod(ids[0])
    return None


def matches(expected, actual):
    """Allow API server defaults. Containers, commands and environment must match in order."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            matches(v, actual.get(k)) for k, v in expected.items()
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(matches(x, y) for x, y in zip(expected, actual, strict=True))
        )
    return actual == expected


class Job:
    def __init__(self, kube, body):
        self.kube = kube
        self.body = body
        meta = body["metadata"]
        ns = meta["namespace"]
        self.name = meta["name"]
        self.selector = {
            "labelSelector": "workbench-attempt=" + meta["labels"]["workbench-attempt"]
        }
        self.jobs = f"/apis/batch/v1/namespaces/{ns}/jobs"
        self.pods = f"/api/v1/namespaces/{ns}/pods"
        self.events = f"/api/v1/namespaces/{ns}/events"
        self.claims = f"/apis/resource.k8s.io/v1/namespaces/{ns}/resourceclaims"
        self.uid = None
        self.conditions = []
        self.pod_uid = None
        self.claim = None

    def get(self, url, params=None):
        r = self.kube.get(url, params=params)
        if r.status_code == 404:
            return None
        return r.raise_for_status().json()

    def create(self):
        try:
            data = self.kube.post(self.jobs, json=self.body).raise_for_status().json()
        except httpx.TransportError:
            data = self.get(self.jobs + "/" + self.name)
            if not data:
                raise
        if not matches(self.body, data):
            raise ValueError("unexpected job spec")
        self.uid = data["metadata"]["uid"]

    def current(self):
        job = self.get(self.jobs + "/" + self.name)
        if not job or job["metadata"]["uid"] != self.uid or "deletionTimestamp" in job["metadata"]:
            raise RuntimeError("job disappeared")
        self.conditions = job.get("status", {}).get("conditions", [])
        pods = self.get(self.pods, self.selector)["items"]
        if not pods and not self.pod_uid:
            return None
        if len(pods) != 1:
            raise RuntimeError("missing or extra Pod")
        pod = pods[0]
        meta = pod["metadata"]
        spec = self.body["spec"]["template"]["spec"]
        owners = [o["uid"] for o in meta["ownerReferences"] if o.get("controller")]
        if (
            owners != [self.uid]
            or self.pod_uid not in (None, meta["uid"])
            or pod["spec"].get("nodeName")
            not in (None, spec["nodeSelector"]["kubernetes.io/hostname"])
            or "deletionTimestamp" in meta
            or not matches(spec, pod["spec"])
        ):
            raise RuntimeError("unverified Pod")
        self.pod_uid = meta["uid"]
        return pod

    def allocated(self, pod):
        for row in pod["status"].get("resourceClaimStatuses", []):
            if row["name"] == "gpu" and row.get("resourceClaimName"):
                self.claim = row["resourceClaimName"]
                claim = self.get(self.claims + "/" + self.claim)
                if claim and any(
                    o["uid"] == self.pod_uid for o in claim["metadata"]["ownerReferences"]
                ):
                    return bool(claim.get("status", {}).get("allocation"))
        return False

    def observations(self):
        uid = self.pod_uid or self.uid
        # Bound optional reads so they cannot stall other attempts' lease renewals.
        response = self.kube.get(
            self.events, params={"fieldSelector": "involvedObject.uid=" + uid}, timeout=2
        )
        rows = response.raise_for_status().json()["items"]
        events = []
        for row in rows:
            if row["involvedObject"]["uid"] != uid:
                continue
            event = {
                "reason": row["reason"],
                "count": row.get("count", 1),
                "time": row.get("lastTimestamp") or row.get("eventTime"),
            }
            # Raw event messages may contain private admission or mount details.
            if self.pod_uid and row["reason"] in ("FailedMount", "FailedAttachVolume"):
                event["ready_path"] = "/ready/" in row.get("message", "")[:512]
            events.append(event)
        return events

    def log(self, pod, role):
        r = self.kube.get(
            self.pods + "/" + pod["metadata"]["name"] + "/log", params={"container": role}
        )
        if r.status_code == 400:
            return ""
        return r.raise_for_status().text

    def delete(self):
        if not self.uid:
            raise RuntimeError("unconfirmed creation, inspect before resuming")
        url = self.jobs + "/" + self.name
        r = self.kube.request(
            "DELETE",
            url,
            json={"propagationPolicy": "Foreground", "preconditions": {"uid": self.uid}},
        )
        if r.status_code != 404:
            r.raise_for_status()

    def _pending_claim(self, claim):
        meta = claim["metadata"]
        owners = meta.get("ownerReferences", [])
        if meta["name"] == self.claim or any(o["uid"] == self.pod_uid for o in owners):
            return True
        if not self.body["spec"]["template"]["spec"].get("resourceClaims"):
            return False
        # A short-lived Pod can disappear before its UID is recorded. Our Job names
        # include a unique attempt ID. Use that prefix only to defer release.
        prefix = self.name + "-"
        return any(o["kind"] == "Pod" and o["name"].startswith(prefix) for o in owners) or any(
            ref["resource"] == "pods" and ref["name"].startswith(prefix)
            for ref in claim.get("status", {}).get("reservedFor", [])
        )

    def gone(self):
        return (
            self.get(self.jobs + "/" + self.name) is None
            and not self.get(self.pods, self.selector)["items"]
            and not any(self._pending_claim(c) for c in self.get(self.claims)["items"])
        )

    def recover(self, uid, pod_uid):
        """Never adopt by name alone. A missing create acknowledgement is ambiguous."""
        actual = self.get(self.jobs + "/" + self.name)
        self.pod_uid = pod_uid
        self.uid = uid
        if actual:
            if not matches(self.body, actual) or uid not in (None, actual["metadata"]["uid"]):
                raise RuntimeError("job identity changed")
            self.uid = actual["metadata"]["uid"]
            if "deletionTimestamp" not in actual["metadata"]:
                pod = self.current()
                if pod:
                    self.allocated(pod)
        elif not uid or not self.gone():
            raise RuntimeError("unconfirmed Job, Pod or claim")

    def release(self):
        import time

        self.delete()
        deadline = time.monotonic() + 70
        while time.monotonic() < deadline:
            if self.gone():
                return
            time.sleep(0.4)
        raise RuntimeError("release not confirmed")
