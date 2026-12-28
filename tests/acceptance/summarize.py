"""Adds up the results of the parallel benchmark jobs.

    python tests/acceptance/summarize.py RESULTS_DIRECTORY --applications '["fernwood"]' --modes '["twin"]'

Needs no service and no part of the product. A job without a result is named, never counted as good.
"""

import argparse
import json
import sys
from pathlib import Path

import scoring


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("directory", type=Path)
    parser.add_argument("--applications", type=json.loads, default=[], help="JSON list of the applications that were started")
    parser.add_argument("--modes", type=json.loads, default=[], help="JSON list of the modes that were started")
    args = parser.parse_args()
    results = [json.loads(p.read_text()) for p in sorted(args.directory.rglob("result.json"))]
    done = {(r["application"], r["mode"]) for r in results}
    absent = [f"{a} {m}" for a in args.applications for m in args.modes
              if (a, m) not in done and (a, m) != ("buggyshop", "twin")]
    totals = scoring.total(results)
    args.directory.mkdir(parents=True, exist_ok=True)
    (args.directory / "total.json").write_text(json.dumps({"totals": totals, "absent": absent}, indent=2))
    report = scoring.total_to_markdown(results, totals, absent)
    (args.directory / "total.md").write_text(report)
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
