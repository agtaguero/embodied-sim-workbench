"""Small synchronous client shared by the Python 3.8 simulator and 3.11 policy."""

import hashlib
import json
import os
import socket
import ssl
import stat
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
    _require_inputs(data, os.environ["ROLE"])
    if evaluation:
        if not task["config"].get("evaluation"):
            raise ValueError("expected an evaluation assignment")
        return task, data["retain"], data.get("start_seed")
    return task, data["retain"]


def _require_inputs(data, role):
    try:
        check_inputs(data, role)
    except (OSError, ValueError) as exc:
        event("missing-input")
        raise SystemExit(44) from exc


def _check_member(root, name, size, folders):
    # A read-only mount lets us check each parent once, without following links.
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("invalid prepared path")
    parent = str(root)
    for part in parts[:-1]:
        parent += "/" + part
        if parent not in folders:
            if not stat.S_ISDIR(os.lstat(parent).st_mode):
                raise ValueError("indirect prepared directory")
            folders.add(parent)
    try:
        info = os.lstat(parent + "/" + parts[-1])
    except FileNotFoundError as exc:
        raise ValueError("missing prepared member") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_size != size:
        raise ValueError("invalid prepared member")


def _check_inventory(data, root, prefix, folders):
    # The CPU job validated the canonical Manifest and every content hash.
    # Authenticate its local index before using any names. Never read scene payloads here.
    inventory = data["inventory"]
    index = inventory["index"]
    if (
        index["path"] != prefix + "/wb-inventory.json"
        or data["sizes"].get(index["path"]) != index["size"]
        or index["sha256"] != data["task"]["config"]["environment"]["sha256"]
    ):
        raise ValueError("unbound environment inventory")
    payload = (root / "wb-inventory.json").read_bytes()
    if digest(payload) != index["sha256"]:
        raise ValueError("changed environment inventory")
    total = 0
    for member in json.loads(payload)["members"]:
        _check_member(root, member["path"], member["size"], folders)
        total += member["size"]
    if total != inventory["size"]:
        raise ValueError("incomplete environment inventory")


def check_inputs(data, role):
    if (
        Path("/bundle-key").read_text() != data["bundle"]
        or data["bundle"] != os.environ["BUNDLE_KEY"]
    ):
        raise ValueError("wrong prepared bundle")
    if role == "data" and "recipe" in data:
        return  # Production data workers have no scene mount.
    if role == "policy":
        prefix, root = "input", Path("/inputs")
    elif role == "benchmark":
        config = data.get("task", {}).get("config", {})
        source = data.get("recipe") or config.get("evaluation") or {}
        prefix = source.get("benchmark", "libero")
        root = Path("/app/third_party/libero") if prefix == "libero" else Path("/materials")
    else:
        raise ValueError("unexpected input role")
    if os.path.realpath(root) != str(root):
        raise ValueError("indirect prepared root")
    folders = set()
    count = 0
    for path, size in data["sizes"].items():
        scope, _, name = path.partition("/")
        if scope == prefix:
            _check_member(root, name, size, folders)
            count += 1
        elif "recipe" in data:
            raise ValueError("unexpected production input")
    if not count:
        raise ValueError("empty prepared bundle")
    if role == "benchmark" and data.get("inventory"):
        _check_inventory(data, root, prefix, folders)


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
    ):
        raise ValueError("unbound production request")
    _require_inputs(data, role)
    return task, recipe
