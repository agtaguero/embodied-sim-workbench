"""Trusted, manually invoked tool. Paths and checks come from the private site configuration."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.delivery.build import Registry, build, export, verify_inputs
from tools.delivery.records import Records
from tools.delivery.release import Helm, qualify, release, run_check, settings
from workbench.storage.capacity import Capacity


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("site", type=Path)
    parser.add_argument("action", choices=("init", "build", "verify", "release"))
    parser.add_argument("revision", nargs="?")
    parser.add_argument("--operation")
    parser.add_argument("--builds", type=Path)
    parser.add_argument("--qualification")
    args = parser.parse_args()
    config = json.loads(args.site.read_bytes())
    store = Records(config["records"])
    capacity = config["capacity"]
    ledger = Capacity(capacity["root"], capacity["volumes"])
    if args.action == "init":
        ledger.initialize()
        store.initialize()
        return
    if not args.revision or not args.operation:
        parser.error("expected revision and --operation")
    if args.action == "verify" and not args.builds:
        parser.error("expected --builds")
    if args.action == "release" and not args.qualification:
        parser.error("expected --qualification")
    registry = Registry(config["registry"])
    operation = f"{args.action}-{args.operation}"
    ledger.reserve(operation, capacity[args.action], large=args.action == "build", exclusive=True)
    with TemporaryDirectory(dir=config["work"]) as work:
        tree = Path(work) / "source"
        export(args.revision, tree)
        target = settings(config, tree)
        if args.action == "build":
            previous = json.loads(args.builds.read_bytes()) if args.builds else {}
            result = build(tree, args.revision, config, store, previous, registry)
        elif args.action == "verify":
            rows = json.loads(args.builds.read_bytes())
            verify_inputs(tree, config["bases"], store, rows)
            for key in rows.values():
                row = store.read("BuildResult", key)
                registry.inspect("candidate", row["image"], row["config"])
            result = qualify(store, rows, target, config["checks"], run_check)
        else:
            proof = store.read("Qualification", args.qualification)
            verify_inputs(tree, config["bases"], store, proof["builds"])

            def references():
                result = run_check(config["references"], {}, target)
                if result.get("passed") is not True or not isinstance(result.get("images"), list):
                    raise RuntimeError("incomplete reference inventory")
                return result["images"]

            def gate(mode):
                if run_check(config["maintenance"][mode], {}, target).get("passed") is not True:
                    raise RuntimeError("unconfirmed site maintenance")

            result = release(
                store,
                registry,
                Helm(config, tree),
                args.qualification,
                target,
                references,
                maintenance=None if config.get("compatible") is True else gate,
            )
    ledger.release(operation, confirmed=True)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
