"""独立消费台账原型。仅接受内置合成演练，真实授权不可由命令行打开。"""
from contextlib import closing
from datetime import date, datetime, timezone
import json
import sqlite3

import pandas as pd

from .catalog import BASE, fingerprint, sha
from .p5 import LOCK, check_lock
from .policy import Window, assess, require
from .rc1 import MONTHS, VERSION

PARTS = ("bars", "benchmark", "shares", "annual", "quarters", "industries", "dividends")
DEMO = "SYNTHETIC_ONLY"


def implementation():
    return fingerprint({p.name: sha(p.read_bytes().replace(b"\r\n", b"\n"))
                        for p in sorted((BASE / "ts3").glob("p5*.py"))})


def calendar(dates):
    result = pd.DatetimeIndex([date.fromisoformat(d) for d in dates]).as_unit("ns")
    require(result.is_unique and result.is_monotonic_increasing and len(result)
            and (result.dayofweek < 5).all(), "bad session calendar")
    return result


def screen(plan, manifest, today):
    require(plan["mode"] == DEMO and plan["version"] == VERSION and plan["rc1"] == LOCK,
            "real execution disabled or wrong version")
    require(plan["executor"] == implementation(), "executor drift")
    require(plan["market"] == "ashare" and plan["source"] == "fixture-v1", "unapproved source")
    sessions, warmup = calendar(plan["sessions"]), calendar(plan["warmup"])
    start = pd.Period(plan["start_month"], freq="M")
    months = pd.period_range(start, periods=MONTHS, freq="M")
    require(sessions.to_period("M").unique().equals(months), "not 24 consecutive months")
    # 合成日历来自独立的工作日规则，不能由待测收益序列或交付文件缩短。
    expected = pd.bdate_range(months[0].start_time, months[-1].end_time)
    require(sessions.equals(expected), "incomplete synthetic calendar")
    require(len(warmup) >= 61 and warmup[-1].to_period("M") == start - 1, "missing prior anchor")
    require(warmup.equals(pd.bdate_range(end=sessions[0]-pd.Timedelta(days=1), periods=len(warmup))),
            "incomplete warmup")
    require(date.fromisoformat(plan["approved_on"]) < start.start_time.date()
            and months[-1].end_time.date() < today, "late approval or unfinished month")
    span = Window("ashare", "*", str(warmup[0].date()), str(months[-1].end_time.date()))
    require(not assess(span)["matches"], "prior sample or warmup overlap")
    require(manifest["plan"] == fingerprint(plan), "approval mismatch")
    hashes = manifest["sha256"]
    require(set(hashes) == set(PARTS) and len(set(hashes.values())) == len(PARTS), "missing or aliased input")
    require(all(len(h) == 64 and set(h) <= set("0123456789abcdef") for h in hashes.values()),
            "invalid digest")
    return warmup, sessions


def provision(path, plan, manifest):
    """演练时模拟独立保管方预置锁。缺失的台账绝不由执行器重建。"""
    require(plan["mode"] == DEMO and plan["source"] == "fixture-v1", "real execution disabled")
    path.touch(exist_ok=False)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        CREATE TABLE approval(id INTEGER PRIMARY KEY CHECK(id=1), plan TEXT NOT NULL, delivery TEXT NOT NULL);
        CREATE TABLE events(state TEXT PRIMARY KEY CHECK(state IN ('claimed','completed','failed')),
                            stamp TEXT NOT NULL, body TEXT NOT NULL);
        CREATE UNIQUE INDEX one_outcome ON events((1)) WHERE state != 'claimed';
        """)
        for table in ("approval", "events"):
            for op in ("UPDATE", "DELETE"):
                db.execute(f"""CREATE TRIGGER no_{op}_{table} BEFORE {op} ON {table}
                              BEGIN SELECT RAISE(ABORT,'append only'); END""")
        with db:
            db.execute("INSERT INTO approval VALUES(1,?,?)", (fingerprint(plan), fingerprint(manifest)))


def event(db, state, body):
    db.execute("INSERT INTO events VALUES(?,?,?)", (state, datetime.now(timezone.utc).isoformat(),
               json.dumps(body, sort_keys=True, allow_nan=False)))


def verify_envelope(db, plan, manifest):
    require(db.execute("SELECT plan,delivery FROM approval").fetchall() == [
        (fingerprint(plan), fingerprint(manifest))], "independent approval or delivery differs")


def database(path, *, readonly=False):
    require(path.resolve(strict=True) == path.absolute(), "redirected ledger")
    mode = "ro" if readonly else "rw"
    return sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=15)


def execute(path, plan, manifest, today, read_part, evaluate):
    """检查元数据，事务提交占用，再首次访问各数据分片。"""
    check_lock()
    warmup, sessions = screen(plan, manifest, today)
    with closing(database(path)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            verify_envelope(db, plan, manifest)
            require(not db.execute("SELECT 1 FROM events").fetchone(), "attempt already consumed")
            event(db, "claimed", dict(version=VERSION, lock=LOCK, plan=fingerprint(plan),
                                      delivery=fingerprint(manifest), mode=DEMO))
        try:
            payload = {}
            for name in PARTS:
                payload[name] = read_part(name)
                require(sha(payload[name]) == manifest["sha256"][name], "input changed: " + name)
            result = evaluate(payload, warmup, sessions)
            require(result["mode"] == DEMO and result["deployable"] is False
                    and result["holdout_allowed"] is False, "unsafe output")
            for name in PARTS:
                require(sha(read_part(name)) == manifest["sha256"][name], "post-read drift: " + name)
            check_lock()
            screen(plan, manifest, today)
            with db:
                verify_envelope(db, plan, manifest)
                event(db, "completed", dict(result=fingerprint(result), receipt=result))
        except BaseException as exc:
            with db:
                event(db, "failed", dict(error=type(exc).__name__))
            raise
    return result


def verify_receipt(path, plan, manifest, result):
    """只验证原裁决摘要，不再次读取样本或执行策略。"""
    check_lock()
    require(plan["mode"] == DEMO and plan["rc1"] == LOCK and plan["executor"] == implementation(),
            "receipt code or lock differs")
    with closing(database(path, readonly=True)) as db:
        verify_envelope(db, plan, manifest)
        events = {k: json.loads(v) for k, v in db.execute("SELECT state,body FROM events")}
        require(set(events) == {"claimed", "completed"} and events["claimed"]["lock"] == LOCK
                and events["claimed"]["plan"] == fingerprint(plan)
                and events["claimed"]["delivery"] == fingerprint(manifest)
                and events["completed"]["receipt"] == result
                and events["completed"]["result"] == fingerprint(result), "receipt mismatch")
