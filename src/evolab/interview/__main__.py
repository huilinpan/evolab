"""Explicit read-only archive audit, freeze, isolated replay and offline verification."""
import argparse
from hashlib import sha256
from pathlib import Path
import sys

from evolab.evidence import decode_json, write_once
from evolab.interview import manifest, replay, sources
from evolab.runner.docker import Unavailable


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m evolab.interview", allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    audit = actions.add_parser("sources", help="verify the three historical sources without execution")
    freeze = actions.add_parser("freeze", help="bind reviewed data to the historical code")
    for cmd in (audit,freeze):
        cmd.add_argument("--history", type=Path, default=Path("runs"))
        cmd.add_argument("--out", type=Path, required=True)
    data = freeze.add_mutually_exclusive_group(required=True)
    data.add_argument("--data", type=Path, help="fixed CPython release data")
    data.add_argument("--sample", type=Path, help="manual words and expected, n1 only")
    run = actions.add_parser("run", help="replay a frozen manifest in local Docker")
    run.add_argument("--out", type=Path, required=True)
    verify = actions.add_parser("verify", help="verify the receipt index and rejudge offline")
    for cmd in (run, verify):
        cmd.add_argument("folder", type=Path)
        cmd.add_argument("--expect", required=True, help="independent file SHA-256")
    args = parser.parse_args(argv)
    try:
        if args.action == "sources":
            result = sources.audit(args.history)
            args.out.mkdir(parents=True, exist_ok=False)
            path = args.out/"sources.json"
            write_once(path, result)
            print("sources_sha256", sha256(sources.read(path)).hexdigest())
        elif args.action == "freeze":
            history = sources.history(args.history/sources.MIXED)
            material = decode_json(sources.read(args.sample or args.data))
            if not isinstance(material, dict):
                raise ValueError("input object required")
            doc = manifest.make(None, history, material) if args.sample else manifest.make(material, history)
            print("manifest_sha256", manifest.save(args.out, doc))
        else:
            if args.action == "run":
                pin = replay.run(args.folder, args.expect, args.out)
                folder = args.out
            else:
                folder, pin = args.folder, args.expect
            result = replay.verify(folder, pin)
            print("index_sha256", pin, result["decision"], len(result["rows"]))
            if result["decision"] not in ("controls_passed","sample_passed"):
                return 1
    except (ValueError, OSError, RecursionError, Unavailable) as exc:
        print(f"interview: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
