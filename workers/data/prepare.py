"""CPU-only, atomic publication of one verified input bundle on a fixed node."""

import fcntl
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from contracts.api.trial import Inputs
from workers.common.session import authorized, canonical, event


def prepare(inputs, original, cache):
    key = inputs.digest()
    original = inputs.origin(original)
    members = inputs.members(original)
    final = cache / key
    with (cache / (key + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if final.exists():
            try:
                if (final / "ready").read_text() != key:
                    raise ValueError("wrong bundle")
                for item in members:
                    item.verify(final)
                return "reused"
            except (OSError, ValueError):
                final.rename(cache / f"quarantine-{uuid4().hex}")
        with TemporaryDirectory(dir=cache) as temp:
            stage = Path(temp) / "bundle"
            for item in members:
                target = stage / item.path
                target.parent.mkdir(parents=True, exist_ok=True)
                source = original / item.path
                if source.resolve() != source or not source.is_file():
                    raise ValueError("invalid source")
                shutil.copyfile(source, target)
                item.verify(stage)
            (stage / "ready").write_text(key)
            stage.rename(final)
    return "prepared"


def main():
    if list(Path("/dev").glob("nvidia[0-9]*")) or Path("/run/containerd/containerd.sock").exists():
        raise RuntimeError("preparation must not have devices or runtime sockets")
    assignment = authorized("/preparation?include_inputs=true")
    key = os.environ["BUNDLE_KEY"]
    if assignment.get("pod") != os.environ["POD_UID"] or assignment.get("key") != key:
        raise PermissionError("preparation not authorized")
    if "inputs" not in assignment:
        raise ValueError("control API did not supply the bound inputs")
    inputs = Inputs.model_validate_json(canonical(assignment["inputs"]))
    if inputs.digest() != key:
        raise ValueError("preparation inputs differ from the job binding")
    result = prepare(inputs, Path("/original"), Path("/cache"))
    event(result, key=key, members=len(inputs.files.members))


if __name__ == "__main__":
    main()
