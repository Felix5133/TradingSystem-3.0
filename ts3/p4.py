"""Freeze and check the A01-RC1 research candidate. No new sample access."""
import argparse
import json
import platform
from uuid import uuid4

import numpy as np
import pandas as pd
import pyarrow

from .catalog import BASE, fingerprint, sha
from .ledger import DB, append, connect, status
from .market import load_cash_dividends, sha256_file
from .p2 import load_panel, plans, save
from .p2_audit import check_files
from .p3 import scenario
from .p3_runs import PARENT, files, sources, verified
from .policy import require
from .rc1 import CAPITAL, COSTS, VERSION, contract, failures, measure

EQUITIES = ("43aea99d9e2748e1b4cac8f7d72e310c", "6671351ab1a84762a637fe4e2cb39f62")
PUBLIC = BASE / "evidence" / "RC1.json"
STORE = DB.parent / "p4"
MODULES = ("__init__", "catalog", "ledger", "policy", "market", "factors", "portfolio", "execution",
           "tax", "reconcile", "p2", "p2_audit", "p3", "p3_runs", "rc1", "p4")
LOCKED = [f"ts3/{name}.py" for name in MODULES] + [
    "requirements-p2.txt", "docs/SPEC/P2.md", "docs/SPEC/P3.md", "docs/SPEC/P4.md",
    "evidence/p2.csv", "evidence/p3_summary.csv", "evidence/p3_proxies.csv", "evidence/p3_carry.csv"]


def text_hash(path):
    return sha(path.read_bytes().replace(b"\r\n", b"\n"))


def settings():
    return dict(contract=contract(), sha256={name: text_hash(BASE / name) for name in LOCKED},
                runtime=dict(python=platform.python_version(), pandas=pd.__version__,
                             numpy=np.__version__, pyarrow=pyarrow.__version__))


def validate(summary, *, public_only=False):
    body = summary["body"]
    require(summary["lock_sha256"] == fingerprint(body), "invalid freeze digest")
    current = settings()
    if public_only:
        current["runtime"] = body["settings"]["runtime"]
    require(body["settings"] == current, "candidate code, contract, evidence or environment changed")
    table = pd.read_csv(BASE / "evidence/p3_summary.csv", index_col="case", float_precision="round_trip")
    for name in COSTS:
        row = body["history"][name]
        require(row["sessions"] == 1455 and row["fills"] == table.loc[name, "fills"], "history count")
        for key, column in (("annual", "annual"), ("net", "net"), ("sharpe", "sharpe"),
                            ("drawdown", "max_dd"), ("tax", "tax"), ("cost", "fees")):
            require(abs(row[key] - table.loc[name, column]) < 1e-10, "public evidence mismatch")
    require(body["state"] == "FROZEN_RESEARCH_ONLY" and body["p5"] == "NOT_RUN", "invalid state")
    require(body["history_failures"] == failures(body["history"]), "invalid history diagnosis")
    return summary["lock_sha256"]


def claim(db, trial, lock):
    seen = db.execute("SELECT kind FROM events WHERE kind LIKE 'p4_%'").fetchall()
    kinds = [s for s, in seen]
    require("p4_frozen" not in kinds, "RC1 already frozen")
    require(kinds.count("p4_started") == kinds.count("p4_failed"), "unfinished RC1 freeze")
    append(db, "p4_started", trial, {"version": VERSION, "settings": lock})


def parent_evidence():
    state = status(verify=True)
    require(not state["pending"] and not state["holdout_allowed"], "P1 safety boundary")
    a, b = [verified(trial, "equities") for trial in EQUITIES]
    hashes = files(a)
    require(hashes == files(b), "P3 replicas differ")
    require(text_hash(a / "summary.csv") == text_hash(BASE / "evidence/p3_summary.csv"), "P3 summary drift")
    require(PARENT.name == json.loads((a / "protocol.json").read_bytes())["parent"], "wrong parent")
    return dict(registry=state["snapshot_sha256"], parent=PARENT.name,
                p2_manifest=fingerprint(check_files(PARENT)), p3_runs=EQUITIES,
                p3_manifest=fingerprint(hashes), targets=sha256_file(PARENT / "targets.parquet"))


def reproduce(out):
    paths, dates = sources()
    panel = load_panel(paths, dates)
    plan, sample = plans(paths, panel, dates)
    del sample
    rows = [(b, d, c, w) for b, group in plan.items() for d, names in group.items() for c, w in names.items()]
    targets = pd.DataFrame(rows, columns=["band", "date", "code", "weight"])
    pd.testing.assert_frame_equal(targets, pd.read_parquet(PARENT / "targets.parquet"), check_exact=True)
    targets.to_parquet(out / "targets.parquet", index=False)
    dividends = load_cash_dividends(paths)
    parent = verified(EQUITIES[0], "equities")
    results = {}
    for name, multiple in COSTS.items():
        row = scenario(out, name, panel, dividends, targets, dates, capital=CAPITAL, cost_mult=multiple)
        for suffix in ("daily", "orders", "holdings"):
            key = f"{name}.{suffix}.parquet"
            pd.testing.assert_frame_equal(pd.read_parquet(out / key), pd.read_parquet(parent / key),
                                          check_exact=True)
        daily = pd.read_parquet(out / f"{name}.daily.parquet")
        require(daily.index.equals(dates) and daily.cash.min() >= 0 and daily.equity.iloc[0] == CAPITAL,
                "account invariant")
        stats = measure(daily.returns.iloc[1:])
        for key in ("net", "annual", "sharpe"):
            require(abs(stats[key] - row[key]) < 1e-10, "independent statistics mismatch")
        require(abs(stats["drawdown"] - row["max_dd"]) < 1e-10, "drawdown mismatch")
        results[name] = dict(**stats, sessions=len(dates)-1, fills=row["fills"], cash_min=row["cash_min"],
                             turnover=float(daily.turnover.sum()), cost=row["fees"], tax=row["tax"])
    return results


def freeze():
    trial = uuid4().hex
    out = STORE / trial
    start = settings()
    require(not PUBLIC.exists(), "public lock exists")
    with connect(write=True) as (db, _):
        claim(db, trial, fingerprint(start))
    print("RC1", trial, flush=True)
    try:
        out.mkdir(parents=True, exist_ok=False)
        save(out / "protocol.json", start)
        parent = parent_evidence()
        history = reproduce(out)
        sources()
        require(parent_evidence() == parent and settings() == start, "drift during freeze")
        body = dict(settings=start, evidence=parent, state="FROZEN_RESEARCH_ONLY", p5="NOT_RUN",
                    history=history, history_failures=failures(history), cash_net=0.,
                    replay_sha256=fingerprint(files(out)))
        summary = dict(body=body, lock_sha256=fingerprint(body))
        digest = validate(summary)
        save(out / "complete.json", summary)
        for item in out.iterdir():
            item.chmod(0o444)
        with connect(write=True) as (db, _):
            append(db, "p4_frozen", trial, {"version": VERSION, "digest": digest})
    except BaseException as exc:
        with connect(write=True) as (db, _):
            append(db, "p4_failed", trial, {"error": type(exc).__name__})
        raise
    export()


def local():
    with connect() as (db, _):
        [(trial, record)] = db.execute("SELECT trial,body FROM events WHERE kind='p4_frozen'").fetchall()
    out = STORE / trial
    summary = json.loads((out / "complete.json").read_bytes())
    require(validate(summary) == json.loads(record)["digest"], "local lock mismatch")
    require(json.loads((out / "protocol.json").read_bytes()) == settings(), "protocol mismatch")
    require(summary["body"]["replay_sha256"] == fingerprint(files(out)), "replay drift")
    return summary


def export():
    save(PUBLIC, local())


def verify(public_only=False):
    summary = json.loads(PUBLIC.read_bytes())
    digest = validate(summary, public_only=public_only)
    if not public_only:
        require(summary == local(), "public lock differs from registry")
        sources()
        require(fingerprint(summary["body"]["evidence"]) == fingerprint(parent_evidence()), "evidence drift")
    print(VERSION, digest, "research only, P5 not run", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["freeze", "verify", "public", "export"])
    action = parser.parse_args().command
    if action == "freeze":
        freeze()
    elif action == "export":
        export()
    verify(action == "public")
