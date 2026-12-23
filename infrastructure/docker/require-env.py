#!/usr/bin/env python3
"""Fail with a useful startup diagnostic when required runtime secrets are unset."""

import os
import sys


def main() -> int:
    if "--" not in sys.argv:
        print("startup check requires '--' followed by a command", file=sys.stderr)
        return 2
    separator = sys.argv.index("--")
    names = sys.argv[1:separator]
    command = sys.argv[separator + 1 :]
    missing = [name for name in names if not os.environ.get(name, "").strip()]
    if missing:
        print(
            f"LedgerFlow startup blocked: required secret {missing[0]} is empty. Run setup.",
            file=sys.stderr,
        )
        return 78
    if not command:
        print("startup check has no command", file=sys.stderr)
        return 2
    os.execvp(command[0], command)  # noqa: S606 - exec without a shell is the point
    return 127


if __name__ == "__main__":
    raise SystemExit(main())
