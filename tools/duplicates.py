# SPDX-License-Identifier: GPL-3.0-or-later
"""Report challenges that the archived catalog holds under two or more categories."""

import argparse
import sys
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ctf_archive_bot.archive import read_catalog  # noqa: E402  # Resolve project modules after initializing the checkout path.
from ctf_archive_bot.duplicates import report  # noqa: E402  # Resolve project modules after initializing the checkout path.


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--catalog",
        type=Path,
        default=Path(".runtime/catalog.json"),
        help="catalog file to inspect (default: .runtime/catalog.json)",
    )
    args = parser.parse_args(argv)
    if not args.catalog.is_file():
        print(f"{parser.prog}: catalog not found: {args.catalog}", file=sys.stderr)
        return 2
    try:
        catalog = read_catalog(args.catalog)
    except (OSError, ValueError) as exc:
        print(f"{parser.prog}: {args.catalog}: {exc}", file=sys.stderr)
        return 2
    lines = report(catalog)
    print("\n".join(lines) if lines else "no duplicate challenges")
    return 0


if __name__ == "__main__":
    sys.exit(main())
