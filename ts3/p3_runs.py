"""P3 独占研究批次，复用 P1 登记及 P2 输入锁。"""
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4
import json

from .catalog import fingerprint
from .ledger import DB, append, connect
from .market import sha256_file
from .p2 import OUTPUT, archive, load_panel, manifest, save, plans
from .p2_audit import check_files
from .policy import require

ROOT = DB.parent / "p3"
PARENT = OUTPUT / "cf4a8d866b154527a850136ebc149969"


def event(trial, kind, body):
    with connect(DB, write=True) as (db, _):
        if kind == "p3_started":
            active = db.execute("""SELECT trial FROM events WHERE kind='p3_started' EXCEPT
                                  SELECT trial FROM events WHERE kind IN ('p3_failed','p3_checked')""").fetchall()
            require(not active, "unresolved P3 run")
        append(db, kind, trial, body)


def files(out):
    return {f.name: sha256_file(f) for f in out.iterdir() if f.name not in ("complete.json", "protocol.json")}


def verified(trial, stage):
    require(len(trial) == 32 and all(c in "0123456789abcdef" for c in trial), "invalid trial")
    out = ROOT / trial
    with connect() as (db, _):
        [record] = db.execute("SELECT body FROM events WHERE trial=? AND kind='p3_checked'", (trial,)).fetchall()
    body = json.loads(record[0])
    expected = json.loads((out / "complete.json").read_bytes())
    require(body["stage"] == stage and body["digest"] == fingerprint(expected)
            and expected == files(out) and body["protocol"] == sha256_file(out / "protocol.json"), "P3 drift")
    return out


def sources():
    with connect() as (db, _):
        require(db.execute("SELECT 1 FROM events WHERE kind='p2_verified' AND trial=?",
                           (PARENT.name,)).fetchone(), "unverified P2")
    check_files(PARENT)
    paths, dates, _ = archive()
    require(manifest(paths) == json.loads((PARENT / "inputs.json").read_bytes()), "input drift")
    return paths, dates


@contextmanager
def batch(stage, modules, **config):
    trial = uuid4().hex
    out = ROOT / trial
    spec = Path(__file__).resolve().parents[1] / "docs/SPEC/P3.md"
    modules = set(modules) | {"p3_runs", "ledger", "market", "p2", "p2_audit", "policy", "catalog"}
    code = {name: sha256_file(Path(__file__).with_name(name + ".py")) for name in sorted(modules)}
    protocol = dict(stage=stage, parent=PARENT.name, trial=trial, spec=sha256_file(spec),
                    config=config, code=code, deployable=False, holdout=False)
    event(trial, "p3_started", protocol)
    print(stage, trial, flush=True)
    try:
        out.mkdir(parents=True, exist_ok=False)
        save(out / "protocol.json", protocol)
        paths, dates = sources()
        yield out, paths, dates
        sources()
        hashes = files(out)
        save(out / "complete.json", hashes)
        event(trial, "p3_checked", dict(stage=stage, digest=fingerprint(hashes),
                                       protocol=sha256_file(out / "protocol.json")))
    except BaseException as exc:
        event(trial, "p3_failed", {"error": type(exc).__name__})
        raise


def phases():
    import pandas as pd
    with batch("phases", ["factors", "portfolio"], sessions=[5, 10]) as (out, paths, dates):
        panel = load_panel(paths, dates)
        months = dates.to_period("M")
        for k in (5, 10):
            signals = pd.DatetimeIndex([dates[0]] + [dates[months == m][k - 1] for m in months.unique()[1:-1]])
            targets, sample = plans(paths, panel, dates, signals=signals)
            rows = [(b, d, c, w) for b, plan in targets.items() for d, basket in plan.items() for c, w in basket.items()]
            pd.DataFrame(rows, columns=["band", "date", "code", "weight"]).to_parquet(
                out / f"phase{k}.parquet", index=False)
            del sample
            print("phase", k, flush=True)


if __name__ == "__main__":
    phases()
