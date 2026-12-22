"""Inspect registered models and save or reuse pinned task presets."""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from v4_runtime.client import ManagerClient
from v4_runtime.plans import PresetStore, read_document, resolve_document


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manager-url", default=os.environ.get("AUTOSLICE_MANAGER_URL", "http://127.0.0.1:8799"))
    parser.add_argument("--token-file")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    sub.add_parser("preset-list")
    p = sub.add_parser("preset-save")
    p.add_argument("name")
    p.add_argument("config", help="Model selection or snapshot JSON")
    for command in ("preset-show", "preset-delete"):
        sub.add_parser(command).add_argument("name")
    args = parser.parse_args()
    store = PresetStore()
    if args.command == "preset-list":
        result = store.list()
    elif args.command == "preset-show":
        result = store.load(args.name)
    elif args.command == "preset-delete":
        store.delete(args.name)
        result = {"deleted": args.name}
    else:
        client = ManagerClient(args.manager_url, token_file=args.token_file)
        if args.command == "list":
            result = client.catalog()
        else:
            snapshot = resolve_document(client, read_document(args.config))
            result = store.save(args.name, snapshot)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as exc:
        print("V4 models:", exc, file=sys.stderr)
        raise SystemExit(1)
