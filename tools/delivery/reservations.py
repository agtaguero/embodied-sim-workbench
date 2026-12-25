"""Operator access to peak reservations, including when the application database is offline."""

import argparse
import json
from pathlib import Path

from workbench.storage.capacity import Capacity


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    parser.add_argument("action", choices=("list", "reserve", "release"))
    parser.add_argument("--operation")
    parser.add_argument("--remaining", type=json.loads)
    parser.add_argument("--previous", type=json.loads)
    parser.add_argument("--large", action="store_true")
    parser.add_argument("--confirmed-idle", action="store_true")
    args = parser.parse_args()
    config = json.loads(args.config.read_bytes())
    db = Capacity(config["root"], config["volumes"])
    if args.action != "list" and not args.operation:
        parser.error("expected --operation")
    if args.action == "reserve":
        if not isinstance(args.remaining, dict):
            parser.error("expected --remaining")
        db.reserve(args.operation, args.remaining, previous=args.previous, large=args.large)
    if args.action == "release":
        db.release(args.operation, confirmed=args.confirmed_idle)
    with db.locked() as state:
        print(json.dumps(state["operations"], sort_keys=True))


if __name__ == "__main__":
    main()
