"""本机单库。登记提交先于研究读取，任何终态都不撤销占用。"""
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3

from .catalog import BASE, calendar_grid, checked, fingerprint, provenance, snapshot
from .policy import HISTORY, Window, check_availability, require, require_research

DB = BASE / ".local" / "governance.sqlite3"
SCHEMA = """
CREATE TABLE registry(id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL, checksum TEXT NOT NULL);
CREATE TABLE events(seq INTEGER PRIMARY KEY, stamp TEXT NOT NULL, kind TEXT NOT NULL,
                    trial TEXT NOT NULL, body TEXT NOT NULL);
CREATE UNIQUE INDEX claims ON events(trial) WHERE kind='reserved';
CREATE UNIQUE INDEX finishes ON events(trial) WHERE kind IN ('failed','completed');
PRAGMA user_version=1;
"""


def append(db, kind, trial, body):
    db.execute("INSERT INTO events(stamp,kind,trial,body) VALUES(?,?,?,?)",
               (datetime.now(timezone.utc).isoformat(), kind, trial, json.dumps(body, sort_keys=True)))


def create(path, registry):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=False)
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCHEMA)
        for table in ("registry", "events"):
            for op in ("UPDATE", "DELETE"):
                db.execute(f"""CREATE TRIGGER block_{table}_{op} BEFORE {op} ON {table}
                               BEGIN SELECT RAISE(ABORT,'append only'); END""")
        with db:
            db.execute("INSERT INTO registry VALUES(1,?,?)",
                       (json.dumps(registry, sort_keys=True), fingerprint(registry)))
            append(db, "initialized", "", {"snapshot": fingerprint(registry["snapshot"])})


def initialize(roots):
    require(not DB.exists(), "registry already exists")
    roots = [root.resolve(strict=True) for root in roots]
    require(not any(DB.resolve().is_relative_to(root) for root in roots), "output in archive")
    create(DB, dict(roots=[str(root) for root in roots], snapshot=snapshot(roots),
                    history=[(source, status, vars(w)) for source, status, w in HISTORY]))


@contextmanager
def connect(path=DB, *, write=False):
    require(path.resolve(strict=True) == path.absolute(), "redirected registry")
    mode = "rw" if write else "ro"
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=15)) as db:
        require(db.execute("PRAGMA user_version").fetchone() == (1,), "unknown schema")
        with db:
            if write:
                db.execute("BEGIN IMMEDIATE")
            body, lock = db.execute("SELECT body,checksum FROM registry WHERE id=1").fetchone()
            registry = json.loads(body)
            require(fingerprint(registry) == lock, "catalog changed")
            require(registry["history"] == [[s, k, vars(w)] for s, k, w in HISTORY],
                    "history changed, review required")
            yield db, registry


def select_inputs(items, window):
    require_research(window)
    selected = [i for i in items if Window(**i["window"]).overlaps(window)]
    require(selected and all(i["window"]["symbol"] == window.symbol for i in selected),
            "only registered series or full A-share panel")
    selected.sort(key=lambda i: i["window"]["start"])
    require(selected[0]["window"]["start"] <= window.start
            and selected[-1]["window"]["end"] >= window.end, "missing coverage")
    for a, b in zip(selected, selected[1:]):
        require(date.fromisoformat(a["window"]["end"]) + timedelta(days=1)
                == date.fromisoformat(b["window"]["start"]), "gap or duplicate")
    require(any(window.start <= day <= window.end for i in selected for day in i["days"]),
            "no session")
    return selected


def reserve(path, trial, family, window, config):
    require(all(re.fullmatch("[A-Za-z0-9_-]{1,64}", key) for key in (trial, family)), "bad id")
    require(isinstance(config, dict) and set(config) == {"decision"}, "missing or unexpected config")
    config = dict(config, purpose="calendar_review_v1", family=family, window=vars(window))
    request = dict(family=family, window=vars(window), config_sha256=fingerprint(config))
    error = None
    with connect(path, write=True) as (db, registry):
        try:
            items = select_inputs(registry["snapshot"]["inputs"], window)
            decision = datetime.fromisoformat(config["decision"])
            for item in items:
                days = item["days"]
                close = datetime.fromisoformat(days[-1] + "T15:00:00+08:00") if window.market == "ashare" else (
                    datetime.fromisoformat(days[-1] + "T00:00:00+00:00") + timedelta(days=1))
                check_availability(close, close, decision)
            request.update(config=config, snapshot_sha256=fingerprint(registry["snapshot"]))
            # 只读取时间列也会打开整个分片，按完整分片占用并追踪同内容副本。
            revisions = [item["revision"] for item in items]
            scopes = [Window(**item["window"]) for item in items]
            for scope in scopes:
                require_research(scope)
            for prior, body in db.execute("SELECT trial,body FROM events WHERE kind='reserved'"):
                old = json.loads(body)
                require(prior != trial, "trial already used")
                require(not set(old["revisions"]).intersection(revisions), "duplicate input")
                require(not any(w.overlaps(Window(**other)) for w in scopes for other in old["scopes"]),
                        "overlapping exposure")
            request.update(revisions=revisions, scopes=[vars(w) for w in scopes])
            append(db, "reserved", trial, request)
        except ValueError as exc:
            error = exc
            append(db, "rejected", trial, dict(request, reason=str(exc)))
    if error is not None:
        raise error
    return Path(registry["roots"][0]), items


def run_trial(path, trial, family, window, config):
    root, items = reserve(path, trial, family, window, config)
    try:
        with connect(path) as (_, registry):
            roots = [Path(r) for r in registry["roots"]]
            expected = registry["snapshot"]
        before = provenance(roots)
        require(before[:2] == (expected["runs"], expected["consumption"]), "source drift")
        for item in items:
            data = checked(root, item["path"], item["revision"])
            require(calendar_grid(data, Window(**item["window"])) == item["days"], "calendar drift")
        for item in items:
            checked(root, item["path"], item["revision"])
        require(provenance(roots) == before, "source drift during trial")
        result = {"files": len(items), "calendar_sha256": fingerprint([i["days"] for i in items])}
    except BaseException as exc:
        with connect(path, write=True) as (db, _):
            append(db, "failed", trial, {"error": type(exc).__name__})
        raise
    with connect(path, write=True) as (db, _):
        append(db, "completed", trial, result)
    return result


def status(path=DB, *, verify=False):
    with connect(path) as (db, registry):
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "database integrity")
        snap = registry["snapshot"]
        counts = dict(db.execute("SELECT kind,count(*) FROM events GROUP BY kind"))
        roots = [Path(r) for r in registry["roots"]]
        pending = [row[0] for row in db.execute(
            "SELECT trial FROM events WHERE kind='reserved' EXCEPT "
            "SELECT trial FROM events WHERE kind IN ('completed','failed')")]
    if verify:
        try:
            require(snapshot(roots) == snap, "source drift")
        except BaseException as exc:
            with connect(path, write=True) as (db, _):
                append(db, "verification_failed", "", {"error": type(exc).__name__})
            raise
    return dict(runs=len(snap["runs"]), inputs=len(snap["inputs"]), events=counts, pending=pending,
                consumed=snap["consumption"].get("window_key"),
                snapshot_sha256=fingerprint(snap), sources_verified=verify, holdout_allowed=False)
