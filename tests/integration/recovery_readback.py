"""Use the stock readers against bytes fetched only from the restored site."""

import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from contracts.api import Run
from workers.data.trajectory import verify_snapshot

from . import test_readback
from .sample import source_inventory


def readback(source):
    with TemporaryDirectory() as temp:
        root = Path(temp) / "snapshot"
        shutil.copytree(source, root)
        run = Run.model_validate_json((root / "run.json").read_bytes())
        sources, _ = source_inventory()
        for row in sources.values():
            row.member.verify(root)
        batches = tuple(s.batch for s in run.results)
        verify_snapshot(root, run.request.config, batches, sources)
        prefixes = tuple((root, batch) for batch in batches)
        test_readback.test_readers(run.request, prefixes, 1)
        test_readback.test_native_time_feedback_terminal_and_png(prefixes)
        print(
            "restored LeRobot and OpenPI",
            len(batches),
            "batches",
            sum(r.steps for b in batches for r in b.results),
            "steps",
        )


if __name__ == "__main__":
    readback(Path("/readback"))
