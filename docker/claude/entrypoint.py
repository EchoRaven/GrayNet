"""Expand --json-schema-file into --json-schema, then exec Claude Code in this disposable home."""

import os
import sys
from pathlib import Path


def main() -> None:
    args = sys.argv[1:]
    if "--json-schema-file" in args:
        index = args.index("--json-schema-file")
        schema = Path(args[index + 1]).read_text(encoding="utf-8")
        args[index : index + 2] = ["--json-schema", schema]
    os.execvp("claude", ["claude", *args])


if __name__ == "__main__":
    main()
