"""Offline A01 custody. Imports no research code and never evaluates a strategy."""
import hashlib
import json
import os
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import stat
import sys
import uuid

LOCK = "190ff7587c2bb4b85fa899f005c28a2fd9bb7bc3b7461f4ba21b32f0362efed5"
PARTS = ("bars", "benchmark", "shares", "annual", "quarters", "industries", "dividends")
VERSION = "A01-RC1"
LOCAL = timezone(timedelta(hours=8))
BLOCK = 1024 * 1024
STATES = {"WAITING_PLAN", "WAITING_MONTH", "REVIEW_REQUIRED", "MISSING", "ARCHIVED",
          "SEALED_PENDING_REVIEW", "QUARANTINED", "FAULT"}
PUBLIC_KEYS = {"version", "utc", "state", "due", "sealed", "validation", "deployable"}


class Rejected(ValueError):
    pass


def ensure(ok):
    if not ok:
        raise Rejected("custody check failed")


def safe(path, directory=False):
    # Inspect all components. The protected parent ACL is the trust boundary.
    for component in (*reversed(path.parents), path):
        info = component.lstat()
        ensure(not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))
        ensure(not stat.S_ISLNK(info.st_mode))
    if directory:
        ensure(stat.S_ISDIR(info.st_mode))
    else:
        ensure(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return path


def digest(obj):
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def unique(pairs):
    obj = dict(pairs)
    ensure(len(obj) == len(pairs))
    return obj


def metadata(path):
    ensure(safe(path).stat().st_size <= 65536)
    result = json.loads(path.read_bytes(), object_pairs_hook=unique)
    ensure(type(result) is dict)
    return result


def month(value, step=0):
    start = date.fromisoformat(value + "-01")
    year, offset = divmod(start.year * 12 + start.month - 1 + step, 12)
    return f"{year:04d}-{offset+1:02d}"


def schedule(plan, today):
    ensure(set(plan) == {"version", "lock", "market", "source", "approved_on", "warmup", "first", "months"})
    ensure(plan["version"] == VERSION and plan["lock"] == LOCK and plan["market"] == "ashare")
    ensure(plan["months"] == 24 and type(plan["months"]) is int)
    ensure(isinstance(plan["source"], str) and plan["source"].strip())
    start = plan["first"]
    warmup = plan["warmup"]
    approved = date.fromisoformat(plan["approved_on"])
    ensure(month(start) == start and month(warmup) == warmup)
    ensure(date(2026, 12, 28) <= approved <= today)
    ensure(approved < date.fromisoformat(warmup + "-01") and "2026-11" < warmup < start)
    current = today.strftime("%Y-%m")
    due = []
    cursor = warmup
    while cursor < min(current, month(start, 24)):
        due.append(cursor)
        cursor = month(cursor, 1)
    return due


def initialize(root):
    safe(root, True)
    folder = safe(root / "state", True)
    ensure(not any(folder.iterdir()))
    (folder / "isolation.probe").write_text("A01 isolation probe", encoding="ascii")
    path = folder / "archive.sqlite3"
    path.touch(exist_ok=False)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        PRAGMA user_version=1;
        CREATE TABLE identity(id INTEGER PRIMARY KEY CHECK(id=1), lock TEXT NOT NULL);
        CREATE TABLE plan(id INTEGER PRIMARY KEY CHECK(id=1), document TEXT NOT NULL);
        CREATE TABLE months(period TEXT PRIMARY KEY, ticket TEXT NOT NULL);
        CREATE TABLE blocks(period TEXT, part TEXT, seq INTEGER, data BLOB NOT NULL,
                            PRIMARY KEY(period,part,seq)) WITHOUT ROWID;
        CREATE TABLE history(id INTEGER PRIMARY KEY, utc TEXT NOT NULL, state TEXT NOT NULL,
                             due INTEGER NOT NULL, sealed INTEGER NOT NULL, review TEXT);
        """)
        with db:
            for table in ("identity", "plan", "months", "blocks", "history"):
                for op in ("UPDATE", "DELETE"):
                    db.execute(f"""CREATE TRIGGER block_{table}_{op} BEFORE {op} ON {table}
                                   BEGIN SELECT RAISE(ABORT,'append only'); END""")
            db.execute("INSERT INTO identity VALUES(1,?)", (LOCK,))


def open_db(root):
    path = safe(root / "state" / "archive.sqlite3")
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = Path(str(path) + suffix)
        if os.path.lexists(sidecar):
            safe(sidecar)
    return sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=30)


def validate_ticket(ticket, period, plan):
    ensure(set(ticket) == {"plan", "period", "sha256"})
    ensure(ticket["plan"] == digest(plan) and ticket["period"] == period)
    hashes = ticket["sha256"]
    ensure(type(hashes) is dict and set(hashes) == set(PARTS))
    for h in hashes.values():
        ensure(isinstance(h, str) and len(h) == 64 and set(h) <= set("0123456789abcdef"))
    return hashes


def ingest(db, folder, period, hashes):
    safe(folder, True)
    ensure({p.name for p in folder.iterdir()} == {part + ".parquet" for part in PARTS})
    for part in PARTS:
        path = safe(folder / (part + ".parquet"))
        before = path.stat()
        ensure(before.st_size > 0)
        h = hashlib.sha256()
        with path.open("rb") as stream:
            for seq, data in enumerate(iter(lambda: stream.read(BLOCK), b"")):
                h.update(data)
                db.execute("INSERT INTO blocks VALUES(?,?,?,?)", (period, part, seq, data))
        after = safe(path).stat()
        ensure((before.st_ino, before.st_size, before.st_mtime_ns) ==
               (after.st_ino, after.st_size, after.st_mtime_ns))
        ensure(h.hexdigest() == hashes[part])


def verify_month(db, period, hashes):
    parts = db.execute("SELECT DISTINCT part FROM blocks WHERE period=?", (period,))
    ensure({row[0] for row in parts} == set(PARTS))
    for part in PARTS:
        h = hashlib.sha256()
        rows = db.execute("SELECT seq,data FROM blocks WHERE period=? AND part=? ORDER BY seq", (period, part))
        for expected, (seq, block) in enumerate(rows):
            ensure(expected == seq and len(block) > 0)
            h.update(block)
        ensure(h.hexdigest() == hashes[part])


def archive(db, root, today):
    ensure(db.execute("PRAGMA user_version").fetchone() == (1,))
    ensure(db.execute("SELECT lock FROM identity").fetchall() == [(LOCK,)])
    if db.execute("SELECT 1 FROM history WHERE state='QUARANTINED'").fetchone():
        return "QUARANTINED", 0, None
    authority = safe(root / "approval", True)
    prior = db.execute("SELECT document FROM plan").fetchone()
    plan_path = authority / "plan.json"
    if not os.path.lexists(plan_path) and not prior:
        return "WAITING_PLAN", 0, None
    plan = metadata(plan_path)
    due = schedule(plan, today)
    if prior:
        ensure(json.loads(prior[0]) == plan)
    else:
        ensure(today < date.fromisoformat(plan["warmup"] + "-01"))
        db.execute("INSERT INTO plan VALUES(1,?)", (json.dumps(plan, sort_keys=True),))
    review_path = authority / "review.json"
    if not os.path.lexists(review_path):
        ensure(not db.execute("SELECT 1 FROM history WHERE review IS NOT NULL").fetchone())
        return "REVIEW_REQUIRED", len(due), None
    review = metadata(review_path)
    ensure(set(review) == {"plan", "reviewed_on", "last_seen", "isolated"})
    ensure(isinstance(review["reviewed_on"], str) and isinstance(review["last_seen"], str))
    ensure(review["plan"] == digest(plan) and review["isolated"] is True)
    reviewed = date.fromisoformat(review["reviewed_on"])
    last = date.fromisoformat(review["last_seen"])
    ensure(date(2026, 11, 30) <= last <= reviewed <= today)
    ensure(reviewed >= date.fromisoformat(plan["approved_on"]))
    ensure(last < date.fromisoformat(plan["warmup"] + "-01"))
    previous = db.execute("SELECT review FROM history WHERE review IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
    if previous:
        old = json.loads(previous[0])
        ensure(old["reviewed_on"] <= review["reviewed_on"] and old["last_seen"] <= review["last_seen"])
    serialized = json.dumps(review, sort_keys=True)
    existing = dict(db.execute("SELECT period,ticket FROM months"))
    ensure(set(existing) <= set(due))
    ensure(not db.execute("SELECT 1 FROM blocks WHERE period NOT IN (SELECT period FROM months)").fetchone())
    seen_bars = set()
    for period, ticket in existing.items():
        original = json.loads(ticket)
        ensure(original == metadata(authority / (period + ".json")))
        hashes = validate_ticket(original, period, plan)
        ensure(hashes["bars"] not in seen_bars)
        seen_bars.add(hashes["bars"])
        verify_month(db, period, hashes)
    if reviewed < today - timedelta(days=31) or (due and reviewed < date.fromisoformat(month(due[-1], 1)+"-01")):
        return "REVIEW_REQUIRED", len(due), serialized
    missing = False
    for period in due:
        if period in existing:
            continue
        ticket_path = authority / (period + ".json")
        # 只有独立管理员最后投放的月票才使该目录可读。
        if not os.path.lexists(ticket_path):
            missing = True
            break
        ticket = metadata(ticket_path)
        hashes = validate_ticket(ticket, period, plan)
        ensure(hashes["bars"] not in seen_bars)
        seen_bars.add(hashes["bars"])
        ingest(db, root / "inbox" / period, period, hashes)
        verify_month(db, period, hashes)
        ensure(metadata(ticket_path) == ticket)
        db.execute("INSERT INTO months VALUES(?,?)", (period, json.dumps(ticket, sort_keys=True)))
    ensure(metadata(plan_path) == plan and metadata(review_path) == review)
    if missing:
        return "MISSING", len(due), serialized
    if not due:
        return "WAITING_MONTH", 0, serialized
    state = "SEALED_PENDING_REVIEW" if due[-1] == month(plan["first"], 23) else "ARCHIVED"
    return state, len(due), serialized


def report(now, state, due=0, sealed=0):
    return dict(version=VERSION, utc=now.isoformat(), state=state, due=due, sealed=sealed,
                validation="LOCKED", deployable=False)


def tick(root, now):
    """One local transaction. A crash leaves either the prior state or the full delivery."""
    today = now.astimezone(LOCAL).date()
    result = report(now, "FAULT")
    try:
        with closing(open_db(root)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("SAVEPOINT delivery")
            try:
                state, due, review = archive(db, root, today)
            except (ValueError, OSError, KeyError, TypeError, OverflowError):
                db.execute("ROLLBACK TO delivery")
                state, due, review = "QUARANTINED", 0, None
            db.execute("RELEASE delivery")
            count = db.execute("SELECT COUNT(*) FROM months").fetchone()[0]
            db.execute("INSERT INTO history(utc,state,due,sealed,review) VALUES(?,?,?,?,?)",
                       (now.isoformat(), state, due, count, review))
            result = report(now, state, due, count)
    except (sqlite3.Error, OSError, Rejected):
        result = report(now, "FAULT")
    return result


def health(doc, now):
    ensure(set(doc) == PUBLIC_KEYS and doc["version"] == VERSION and doc["state"] in STATES)
    ensure(doc["validation"] == "LOCKED" and doc["deployable"] is False)
    ensure(all(type(doc[k]) is int and doc[k] >= 0 for k in ("due", "sealed")))
    stamp = datetime.fromisoformat(doc["utc"])
    ensure(stamp.utcoffset() == timedelta(0))
    age = now - stamp
    if not timedelta(0) <= age <= timedelta(hours=36):
        return "STALE"
    if doc["state"] in ("ARCHIVED", "SEALED_PENDING_REVIEW", "WAITING_MONTH"):
        ensure(doc["due"] == doc["sealed"])
        ensure((doc["due"] == 0) == (doc["state"] == "WAITING_MONTH"))
        if doc["state"] == "SEALED_PENDING_REVIEW":
            ensure(doc["sealed"] > 24)
    return doc["state"]


def publish(folder, doc):
    safe(folder, True)
    ensure(set(doc) == PUBLIC_KEYS)
    temp = folder / (uuid.uuid4().hex + ".tmp")
    with temp.open("x", encoding="ascii") as stream:
        json.dump(doc, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, folder / "health.json")


def main():
    root = Path(__file__).resolve().parent.parent
    ensure(os.name == "nt" and root == Path(r"C:\ProgramData\QuantVerifier"))
    now = datetime.now(timezone.utc)
    if sys.argv[1:] == ["init"]:
        initialize(root)
        return 0
    if sys.argv[1:] == ["tick"]:
        doc = tick(root, now)
        publish(root / "health", doc)
    elif sys.argv[1:] == ["status"]:
        doc = metadata(root / "health" / "health.json")
    else:
        raise Rejected("unsupported action")
    state = health(doc, now)
    print(state)
    return 0 if state in {"ARCHIVED", "WAITING_MONTH", "SEALED_PENDING_REVIEW"} else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        print("FAULT")
        raise SystemExit(3)
