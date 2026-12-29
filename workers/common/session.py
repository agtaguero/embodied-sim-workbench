"""Small synchronous client shared by the Python 3.8 simulator and 3.11 policy."""

import hashlib
import json
import os
import socket
import ssl
import struct
import time
import urllib.error
import urllib.request
from pathlib import Path

PORT = 7755
TOKEN = Path("/identity/token")


def event(what, **values):
    os.write(1, (json.dumps({"event": what, "at": time.time(), **values}) + "\n").encode())


def canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open(path, method, body):
    # Projected tokens rotate. Never forward the bearer to a returned object URL.
    headers = {
        "Authorization": "Bearer " + TOKEN.read_text().strip(),
        "Content-Type": "application/json",
    }
    req = urllib.request.Request(
        os.environ["CONTROL"] + path, data=body, method=method, headers=headers
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile="/trust/api.crt")),
        NoRedirect(),
    )
    return opener.open(req, timeout=90)


def download(path, output):
    with _open(path, "GET", None) as response:
        while chunk := response.read(1024 * 1024):
            output.write(chunk)


def request(path, method="GET", body=None):
    with _open(path, method, body) as response:
        return json.load(response)


def authorized(path):
    deadline = time.monotonic() + 60
    while True:
        try:
            return request(path)
        except urllib.error.HTTPError as exc:
            if exc.code != 425 or time.monotonic() >= deadline:
                raise
        except urllib.error.URLError as exc:
            # A pod can start before its Service route is usable. Only repeat
            # the assignment GET, and never mask a TLS or authorization error.
            if not isinstance(exc.reason, ConnectionRefusedError) or time.monotonic() >= deadline:
                raise
        time.sleep(0.3)


def assignment(*, evaluation=False):
    data = authorized("/instance")
    task = data["task"]
    binding = task["binding"]
    if (
        binding["pod_uid"] != os.environ["POD_UID"]
        or binding["run_id"] != os.environ["RUN_ID"]
        or digest(canonical(task["config"])) != binding["config_sha256"]
    ):
        raise RuntimeError("wrong assignment")
    try:
        check_inputs(data, os.environ["ROLE"])
    except (OSError, ValueError) as exc:
        event("missing-input")
        raise SystemExit(44) from exc
    if evaluation:
        if not task["config"].get("evaluation"):
            raise ValueError("expected an evaluation assignment")
        return task, data["retain"], data.get("start_seed")
    return task, data["retain"]


def check_inputs(data, role):
    # The CPU job owns full checksums. Recheck the sealed bundle and local entries only.
    if (
        Path("/bundle-key").read_text() != data["bundle"]
        or data["bundle"] != os.environ["BUNDLE_KEY"]
    ):
        raise ValueError("wrong prepared bundle")
    prefix, root = {
        "benchmark": ("libero", Path("/app/third_party/libero")),
        "policy": ("input", Path("/inputs")),
    }[role]
    provider = data.get("task", {}).get("config", {}).get("evaluation", {}).get("benchmark")
    if role == "benchmark" and provider and provider != "libero":
        prefix, root = provider, Path("/materials")
    count = 0
    for path, size in data["sizes"].items():
        scope, _, name = path.partition("/")
        if scope == prefix:
            target = root / name
            if target.resolve() != target or not target.is_file() or target.stat().st_size != size:
                raise ValueError("missing prepared member")
            count += 1
    if not count:
        raise ValueError("empty prepared bundle")


def send(stream, data):
    stream.sendall(struct.pack("!I", len(data)) + data)


def receive(stream):
    def read(length):
        data = bytearray()
        while len(data) < length:
            chunk = stream.recv(length - len(data))
            if not chunk:
                raise EOFError("other role disconnected")
            data.extend(chunk)
        return bytes(data)

    size = struct.unpack("!I", read(4))[0]
    if not 0 < size <= 2**20:
        raise ValueError("invalid message size")
    return read(size)


def connect():
    deadline = time.monotonic() + 90
    while True:
        try:
            return socket.create_connection(("127.0.0.1", PORT), timeout=150)
        except ConnectionRefusedError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


def exchange(stream, task, cursor, payload):
    checksum = digest(payload)
    message = {
        "schema_version": "execution/1",
        "binding": task["binding"],
        "kind": "observation",
        "cursor": cursor,
        "payload_sha256": checksum,
    }
    send(stream, canonical(message))
    send(stream, payload)
    response = json.loads(receive(stream))
    actions = response.pop("actions")
    expected = {
        "schema_version": "execution/1",
        "binding": task["binding"],
        "kind": "actions",
        "cursor": cursor,
        "observation_sha256": checksum,
    }
    if response != expected or len(actions) != task["config"]["policy"]["horizon"]:
        raise ValueError("stale or incomplete action response")
    return actions


def native_assignment(role):
    data = authorized("/instance")
    task = data["task"]
    recipe = data["recipe"]
    config = task["config"]
    binding = task["binding"]
    if (
        binding["run_id"] != os.environ["RUN_ID"]
        or binding["pod_uid"] != os.environ["POD_UID"]
        or digest(canonical(config)) != binding["config_sha256"]
        or digest(canonical(recipe)) != config["protocol"]["sha256"]
        or config["policy"] is not None
        or len(config["work"]) != 1
        or {p["role"] for p in config["participants"]} != {"benchmark", "data"}
        or data["bundle"] != os.environ["BUNDLE_KEY"]
        or Path("/bundle-key").read_text() != data["bundle"]
    ):
        raise ValueError("unbound production request")
    if role == "benchmark":
        key = recipe["benchmark"]
        root = Path("/app/third_party/libero") if key == "libero" else Path("/materials")
        try:
            if not data["sizes"]:
                raise ValueError("empty inputs")
            for path, size in data["sizes"].items():
                scope, _, name = path.partition("/")
                target = root / name
                if (
                    scope != key
                    or not name
                    or name.startswith("/")
                    or target.resolve() != target
                    or not target.is_file()
                    or target.stat().st_size != size
                ):
                    raise ValueError("incomplete production inputs")
        except (OSError, ValueError) as exc:
            event("missing-input")
            raise SystemExit(44) from exc
    return task, recipe
