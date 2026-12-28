#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-options-all-week-01.

Copies PREDICTED.json (the bind-by-receipt file linking this entry to
its predicted.gg agent) from the bot directory to the output
directory, byte for byte. Nothing else is scored from the sandbox.

Environment:
  MAKEFUN_BOT_DIR     source directory (default /bot)
  MAKEFUN_OUTPUT_DIR  destination directory (default /output)

The output directory is only created if missing; it is never removed
or emptied (in the grader it is a mount point). The copy is written
with mode 0644 and is byte-identical across runs.
"""

import os
import sys


def source_path() -> str:
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR", "/bot")
    candidate = os.path.join(bot_dir, "PREDICTED.json")
    if os.path.isfile(candidate):
        return candidate
    # Local runs outside the sandbox: fall back to the file shipped
    # beside this entrypoint in the repository root.
    beside = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "PREDICTED.json")
    if os.path.isfile(beside):
        return beside
    return candidate


def copy_bind_file() -> str:
    src = source_path()
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    os.makedirs(out_dir, exist_ok=True)
    dst = os.path.join(out_dir, "PREDICTED.json")
    with open(src, "rb") as fh:
        data = fh.read()
    with open(dst, "wb") as fh:
        fh.write(data)
    os.chmod(dst, 0o644)
    return dst


def main() -> int:
    try:
        dst = copy_bind_file()
    except OSError as exc:
        print(f"main.py: cannot copy PREDICTED.json: {exc}",
              file=sys.stderr)
        return 1
    print(f"copied PREDICTED.json to {dst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
