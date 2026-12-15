#!/usr/bin/env python3
"""Version link between the two repositories.

    check_versions.py <required> <actual>

Succeeds when <actual> is the same major version as <required> and not older.
Used by Pipeline 1 (infra repo: does the pinned app need a newer infra?) and
by Pipeline 2 (app repo: is the deployed infra new enough for this app?).
Standard library only, so it runs anywhere.
"""
import re
import sys


def parse(text):
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", text.strip())
    if not match:
        raise ValueError("not a version like 1.2.3: %r" % text)
    return tuple(int(part) for part in match.groups())


def compatible(required, actual):
    need, have = parse(required), parse(actual)
    return have[0] == need[0] and have >= need


def main(argv):
    if len(argv) != 3:
        print(__doc__)
        return 2
    required, actual = argv[1], argv[2]
    try:
        ok = compatible(required, actual)
    except ValueError as err:
        print("ERROR: %s" % err)
        return 2
    if ok:
        print("OK: version %s satisfies >= %s (same major)" % (actual, required))
        return 0
    print("ERROR: version %s does not satisfy >= %s (same major)" % (actual, required))
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
