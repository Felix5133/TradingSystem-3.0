"""研究端只检查登记、清单和冻结身份，或运行隔离的合成演练。"""
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pandas as pd

from .catalog import fingerprint, provenance
from .ledger import connect
from .p4 import PUBLIC, local, validate
from .policy import HISTORY, require
from .rc1 import MONTHS, VERSION

LOCK = "190ff7587c2bb4b85fa899f005c28a2fd9bb7bc3b7461f4ba21b32f0362efed5"
SHANGHAI = timezone(timedelta(hours=8))


def check_lock():
    summary = json.loads(PUBLIC.read_bytes())
    require(validate(summary) == LOCK, "unexpected RC1 lock")
    return summary


def boundary(today, frozen_day):
    end = max(pd.Timestamp(w.end) for _, _, w in HISTORY if w.market == "ashare")
    last_full = pd.Period(today, freq="M") - 1
    # 批准必须事前完成。此处只算日历下界，不指定或授权实际起点。
    first = max(end.to_period("M"), pd.Period(frozen_day, freq="M")) + 1
    elapsed = max(0, last_full.ordinal - first.ordinal + 1)
    return dict(as_of=str(today), excluded_through=str(end.date()), last_complete_month=str(last_full),
                earliest_theoretical_start=str(first), earliest_theoretical_end=str(first + MONTHS - 1),
                elapsed_full_months=elapsed, required_months=MONTHS)


def preflight():
    summary = check_lock()
    require(summary == local(), "public and local RC1 differ")
    with connect() as (db, registry):
        [(stamp,)] = db.execute("SELECT stamp FROM events WHERE kind='p4_frozen'").fetchall()
        events = db.execute("SELECT kind,body FROM events WHERE kind='reserved' OR kind LIKE 'p5_%'").fetchall()
    snapshot = registry["snapshot"]
    require(fingerprint(snapshot) == summary["body"]["evidence"]["registry"], "registry drift")
    # provenance 仅读取前代请求、协议、完成标记和清单，不读取行情内容。
    roots = [Path(p) for p in registry["roots"]]
    require(provenance(roots)[:2] == (snapshot["runs"], snapshot["consumption"]), "review source drift")
    exposures = [w for kind, body in events if kind == "reserved"
                 for w in json.loads(body)["scopes"] if w["market"] == "ashare"]
    times = boundary(datetime.now(SHANGHAI).date(), datetime.fromisoformat(stamp).astimezone(SHANGHAI).date())
    reasons = ["NO_APPROVED_INDEPENDENT_DELIVERY", "REAL_EXECUTION_DISABLED"]
    if times["elapsed_full_months"] < MONTHS:
        reasons.insert(0, "INSUFFICIENT_COMPLETE_MONTHS")
    if exposures or any(kind.startswith("p5_") for kind, _ in events):
        reasons.append("REVIEW_ADDITIONAL_EXPOSURE")
    return dict(version=VERSION, rc1=LOCK, status="BLOCKED", reasons=reasons, **times,
                registry_runs=len(snapshot["runs"]), latest_panel_end=max(
                    i["window"]["end"] for i in snapshot["inputs"] if i["window"]["market"] == "ashare"),
                eligible_windows=0, real_data_opened=False, attempt_spent_by_check=False,
                holdout_allowed=False, deployable=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("preflight", help="只读检查冻结身份和已登记范围")
    commands.add_parser("rehearse", help="仅运行内置合成输入")
    commands.add_parser("receipt", help="只读验证合成回执").add_argument("trial")
    args = parser.parse_args()
    if args.command in (None, "preflight"):
        print(json.dumps(preflight(), indent=2))
        return 2
    from .p5_demo import receipt, rehearse
    result = receipt(args.trial) if args.command == "receipt" else rehearse()
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
