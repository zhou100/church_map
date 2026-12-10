"""Write the private first-run baseline from an inspection and the owner's count.

The count must come from the source side, independently of the inspection
(docs/plans/analytics_cloud_snapshot.md). Only the identity and scope are taken
from the inspection report; its observed row count is never copied. The output
file is new, mode 0600, and stays private. Stdout is status only.

    python -m analytics.scripts.first_baseline --inspection <report.json> \
        --expected-rows <owner count> --out <baseline.json>
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys

from analytics.scripts.cloud_snapshot import SCOPE, GateError, SafeParser


def baseline(inspection: dict, expected_rows: int) -> dict:
    identity = inspection.get("identity")
    if (not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity)
            or inspection.get("scope") != SCOPE or inspection.get("accepted") is not False):
        raise GateError("invalid_previous_metadata")
    if type(expected_rows) is not int or expected_rows <= 0:
        raise GateError("initial_baseline_required")
    return {"identity": identity, "scope": SCOPE, "expected_rows": expected_rows}


def main(argv=None):
    try:
        p = SafeParser(description=__doc__)
        p.add_argument("--inspection", type=Path, required=True)
        p.add_argument("--expected-rows", required=True)
        p.add_argument("--out", type=Path, required=True)
        args = p.parse_args(argv)
        if not re.fullmatch(r"[1-9][0-9]{0,8}", args.expected_rows):
            raise GateError("initial_baseline_required")
        record = baseline(json.loads(args.inspection.read_text()), int(args.expected_rows))
        with args.out.open("x", encoding="utf-8") as out:
            os.chmod(args.out, 0o600)
            json.dump(record, out)
    except Exception:
        print(json.dumps({"step": "first_baseline", "status": "failed"}))
        return 1
    print(json.dumps({"step": "first_baseline", "status": "ok"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
