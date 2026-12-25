"""Single-GPU host observer. This program never allocates a device."""

import argparse
import os
import subprocess
import time
from pathlib import Path

from workbench.storage.capacity import load, save


def query(field):
    return subprocess.check_output(
        ["nvidia-smi", "--format=csv,noheader,nounits", "--query-" + field],
        text=True,
        timeout=3,
    ).strip()


def observe():
    sampled = time.time()
    uuid, free = query("gpu=uuid,memory.free").split(",")
    if not uuid.startswith("GPU-") or not free.strip().isdigit():
        raise ValueError("expected one GPU with measurable free memory")
    processes = query("compute-apps=pid")
    return dict(sampled=sampled, uuid=uuid, free=int(free), idle=not processes)


class Device:
    def __init__(self, path, uuid):
        self.path = Path(path)
        self.uuid = uuid

    def available(self, *, idle):
        try:
            row = load(self.path)
            if (
                self.uuid == row["uuid"]
                and 0 <= time.time() - row["sampled"] <= 8
                and (not idle or row["idle"] is True)
                and type(row["free"]) is int
                and row["free"] >= 0
            ):
                return row["free"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    path = parser.parse_args().path
    os.umask(0o077)
    while True:
        save(path, observe())
        time.sleep(2)


if __name__ == "__main__":
    main()
