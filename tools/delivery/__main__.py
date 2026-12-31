"""Trusted one-shot commands. Paths and checks come from the private site configuration."""

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.delivery.automatic import Delivery, select_tool
from tools.delivery.build import Registry, build, export, verify_inputs
from tools.delivery.records import Records, pinned
from tools.delivery.release import Helm, qualify, release, run_check, settings
from workbench.storage.capacity import Capacity, digest, load, save


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("site", type=Path)
    parser.add_argument(
        "action",
        choices=(
            "init",
            "build",
            "verify",
            "release",
            "authorize",
            "pause",
            "auto",
            "status",
            "reconcile",
            "switch-tool",
            "takeover",
        ),
    )
    parser.add_argument("revision", nargs="?")
    parser.add_argument("--operation")
    parser.add_argument("--builds", type=Path)
    parser.add_argument("--qualification")
    parser.add_argument("--tool")
    parser.add_argument("--active")
    parser.add_argument("--until", type=int, help="authorization deadline, UTC epoch seconds")
    parser.add_argument("--decision", choices=("resume", "withdraw", "rollback", "retry-install"))
    args = parser.parse_args()
    config = json.loads(args.site.read_bytes())
    store = Records(config["records"])
    capacity = config["capacity"]
    ledger = Capacity(capacity["root"], capacity["volumes"])
    if args.action == "init":
        if args.tool and pinned(args.tool) != os.environ.get("WB_TOOL_IMAGE"):
            parser.error("expected the running bootstrap digest")
        if store.root.exists():
            parser.error("existing site records")
        ledger.initialize()
        store.initialize(tool=args.tool)
        return
    if args.action == "status":
        result = load(store.pointer)
    elif args.action == "pause":
        with store.exclusive(reconcile=True) as state:
            state["automation"]["paused"] = True
            save(store.pointer, state)
            result = state["automation"]
    elif args.action == "authorize":
        result = Delivery(args.site).authorize(args.revision, args.active, args.until)
    elif args.action == "auto":
        result = Delivery(args.site).auto()
    elif args.action == "reconcile":
        if not args.operation or not args.decision:
            parser.error("expected --operation and --decision")
        result = Delivery(args.site).reconcile(args.operation, args.decision)
    elif args.action in ("switch-tool", "takeover"):
        result = select_tool(store, config, args.tool, takeover=args.action == "takeover")
    else:
        if not args.revision or not args.operation:
            parser.error("expected revision and --operation")
        if args.action == "verify" and not args.builds:
            parser.error("expected --builds")
        if args.action == "release" and not args.qualification:
            parser.error("expected --qualification")
        with store.invocation() as owned:
            if not owned:
                raise RuntimeError("delivery still active")
            with store.exclusive() as state:
                if state.get("delivery"):
                    raise RuntimeError("reconcile interrupted delivery")
                if state.get("tools") and state["tools"]["current"] != os.environ.get(
                    "WB_TOOL_IMAGE"
                ):
                    raise ValueError("wrong tool")
                if state.get("automation") and not state["automation"]["paused"]:
                    raise ValueError("pause automatic delivery before intervening")
            result = manual(args, config, store, ledger)
    print(json.dumps(result, sort_keys=True))


def manual(args, config, store, ledger):
    capacity = config["capacity"]
    registry = Registry(config["registry"], readback=config["work"], capacity=capacity)
    operation = f"{args.action}-{args.operation}"
    ledger.reserve(operation, capacity[args.action], large=args.action == "build", exclusive=True)
    with TemporaryDirectory(dir=config["work"]) as work:
        tree = Path(work) / "source"
        export(args.revision, tree)
        # The first worker image must exist before it can be bound to a template.
        if args.action != "build":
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
            result = qualify(
                store,
                rows,
                target,
                config["checks"],
                run_check,
                source=args.revision,
                policy=digest(config),
            )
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

            def guard(state):
                if (
                    digest(json.loads(args.site.read_bytes())) != digest(config)
                    or settings(config, tree) != target
                ):
                    raise RuntimeError("installation target differs")
                verify_inputs(tree, config["bases"], store, proof["builds"])

            result = release(
                store,
                registry,
                Helm(config, tree),
                args.qualification,
                target,
                references,
                maintenance=None if config.get("compatible") is True else gate,
                guard=guard,
                source=args.revision,
                policy=digest(config),
                operation=operation,
            )
    ledger.release(operation, confirmed=True)
    return result


if __name__ == "__main__":
    main()
