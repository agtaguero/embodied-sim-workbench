"""Generate the same synthetic input versions for the controller and the readback container."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from contracts import Version
from contracts.api import CreateRun, Manifest, Requirements
from contracts.artifacts import Member
from contracts.execution import Assignment

FIXTURES = Path(__file__).parents[1] / "fixtures"
NATIVE = Version(**json.loads((FIXTURES / "source.json").read_bytes())["version"])


def request_for(task):
    manifest = Manifest(members=(Member.measure(FIXTURES, "native.jsonl"),))
    ref = manifest.version("material")
    config = task.config.model_copy(
        update={
            "task": ref,
            "environment": ref,
            "protocol": ref,
            "policy": task.config.policy.model_copy(
                update={"weights": manifest.version("weights"), "normalization": ref}
            ),
            "participants": tuple(
                p.model_copy(update={"launch_spec": ref}) for p in task.config.participants
            ),
            "work": tuple(
                w.model_copy(update={"initial_condition": ref}) for w in task.config.work
            ),
        }
    )
    return CreateRun(
        config=config,
        requirements=Requirements(cpu_millis=1000, memory_bytes=1 << 30, gpus=0),
        sources=(NATIVE,),
    )


def export():
    from workers.data.trajectory import verify_snapshot

    from .sample import snapshots, source_inventory

    task = Assignment.model_validate_json((FIXTURES / "task.json").read_bytes())
    config = request_for(task).config
    binding = task.binding.model_copy(update={"config_sha256": config.digest()})
    assignment = Assignment(
        schema_version="execution/1", kind="task", binding=binding, config=config
    )
    inventory, _ = source_inventory()
    prefix = ()
    with TemporaryDirectory() as temp, ZipFile("/tmp/prefixes.zip", "w") as archive:
        for root, batch in snapshots(Path(temp), assignment):
            prefix += (batch,)
            verify_snapshot(root, config, prefix, inventory)
            for path in root.rglob("*"):
                if path.is_file():
                    archive.write(path, f"{batch.batch_index}/{path.relative_to(root)}")


if __name__ == "__main__":
    export()
