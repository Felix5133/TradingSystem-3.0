"""python -m ts3 --help"""
import argparse
import json
from pathlib import Path
import sqlite3

from .ledger import DB, connect, initialize, run_trial, status
from .policy import Window, assess


def main():
    parser = argparse.ArgumentParser(description="P1 本机离线治理，禁止封存准入")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="只读导入原版、1.0、2.0").add_argument("roots", type=Path, nargs=3)
    commands.add_parser("status", help="查看本机台账")
    commands.add_parser("verify", help="核对来源和时间列")
    commands.add_parser("events", help="按序查看占用、拒绝及结果")
    for name in ("check", "trial"):
        cmd = commands.add_parser(name, help="检查封存禁入" if name == "check" else "登记并复核研究分片日历")
        cmd.add_argument("market", choices=["ashare", "crypto"])
        cmd.add_argument("symbol")
        cmd.add_argument("start")
        cmd.add_argument("end")
        if name == "trial":
            cmd.add_argument("--trial", required=True)
            cmd.add_argument("--family", required=True)
            cmd.add_argument("--decision", required=True, help="含时区的 ISO 8601 截止时刻")
    args = parser.parse_args()
    try:
        if args.command in ("trial", "check"):
            window = Window(args.market, args.symbol, args.start, args.end)
            if args.command == "check":
                print(json.dumps(assess(window)))
                return 2
            result = run_trial(DB, args.trial, args.family, window, {"decision": args.decision})
        elif args.command == "events":
            with connect() as (db, _):
                result = [dict(seq=i, stamp=t, kind=k, trial=key, detail=json.loads(body))
                          for i, t, k, key, body in db.execute("SELECT * FROM events ORDER BY seq")]
        else:
            if args.command == "init":
                initialize(args.roots)
            result = status(verify=args.command == "verify")
        print(json.dumps(result, indent=2))
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
