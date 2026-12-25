"""Separate background process so a slow object store never stalls device reconciliation."""

import json
import time
from pathlib import Path

from apps.api.trial import database, make_registry
from workbench.execution.retention import sweep


def main():
    registry = make_registry(database(), json.loads(Path("/auth/s3.json").read_bytes()))
    while True:
        if not sweep(registry):
            time.sleep(3)


if __name__ == "__main__":
    main()
