"""Run with a dedicated operator credential, never a candidate workload identity."""

import argparse
import os
from pathlib import Path

from contracts.api.trial import Trial
from workbench.execution.gates import activate, maintenance, window
from workbench.storage.database import Database


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action", choices=("draining", "closed", "open", "window", "end", "activate")
    )
    parser.add_argument("--binding", type=Path)
    parser.add_argument("--previous")
    parser.add_argument("--operation")
    parser.add_argument("--seconds", type=int)
    args = parser.parse_args()
    with Database(os.environ["PG_DSN"]).session() as db:
        if args.action == "activate":
            if not args.binding:
                parser.error("expected --binding")
            print(activate(db, Trial.model_validate_json(args.binding.read_bytes()), args.previous))
        elif args.action in ("window", "end"):
            print(window(db, args.operation, seconds=args.seconds, released=args.action == "end"))
        else:
            maintenance(db, args.action)
            print(args.action)


if __name__ == "__main__":
    main()
