"""A tiny file-backed notes CLI used by the F2 evaluation fixture."""

import argparse
import json
from pathlib import Path


def main(argv=None):
    parser = argparse.ArgumentParser(description="Store and list short notes.")
    parser.add_argument("--file", type=Path, default=Path("notes.json"),
                        help="JSON data file (default: notes.json)")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="append a note")
    add.add_argument("text", help="note text")
    commands.add_parser("list", help="print notes in insertion order")
    args = parser.parse_args(argv)

    try:
        try:
            notes = json.loads(args.file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            notes = []
        if not isinstance(notes, list) or any(
                not isinstance(note, str) for note in notes):
            raise ValueError("data must be a JSON array of strings")
        if args.command == "add":
            notes.append(args.text)
            args.file.write_text(
                json.dumps(notes, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
        else:
            for note in notes:
                print(note)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
