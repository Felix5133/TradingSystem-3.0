"""P2 四档月频基准回放。仅从 P1 登记的本机档案读取。"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pandas as pd

from . import market as m
from .catalog import fingerprint, provenance
from .execution import replay
from .factors import score_months
from .ledger import DB, append, connect
from .policy import Window, require, require_research
from .portfolio import build_targets
from .tax import after_tax

CAPITAL = 20_000_000.0
SCORES = dict(zip(m.ALL_BANDS, ("ts2_small_def3", "ts2_ortho_mid", "ts2_ortho_mid", "ts2_ortho_large")))
REFERENCE = "485a55d2dc4a496b9be42fe3e6ee9142"
OUTPUT = DB.parent / "p2"
WINDOW = Window("ashare", "*", "2019-07-01", "2025-12-31")


def save(path, obj):
    with path.open("x", encoding="utf8") as stream:
        json.dump(obj, stream, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)


def archive():
    with connect() as (_, registry):
        roots = [Path(s) for s in registry["roots"]]
        snap = registry["snapshot"]
    require_research(WINDOW)
    require(provenance(roots)[:2] == (snap["runs"], snap["consumption"]), "P1 history changed")
    days = [d for i in snap["inputs"] if i["calendar"] == "CN_SESSION"
            for d in i["days"] if "2019-12-31" <= d <= WINDOW.end]
    return m.DataPaths(roots[0]), pd.DatetimeIndex(days), roots[2] / "experiments" / REFERENCE


def manifest(paths):
    data = paths.daily_dir.parent
    files = [paths.panel_source / "history.parquet", paths.index_dir / "000300.parquet",
             paths.daily_dir / "daily-complete.parquet", paths.daily_dir / "2019.parquet",
             paths.industry_dir / "qlib.zip.range"]
    for directory in ("daily", "index", "industry", "boundary", "quarter", "quarter_seed", "r6_dividend"):
        files.append(data / directory / "manifest.json")
    for directory in ("quarter", "quarter_seed"):
        files.append(data / directory / "quarter.parquet")
    files.extend(paths.financial_dir.glob("*/*.json"))
    files.extend(paths.dividend_dir.glob("*.json"))
    files.extend(paths.boundary_dir.glob("202[0-5]*.parquet"))
    require(all(p.resolve(strict=True) == p for p in files), "redirected archive input")
    hashes = {p.relative_to(data.parents[1]).as_posix(): m.sha256_file(p) for p in sorted(set(files))}
    daily = json.loads((paths.daily_dir / "manifest.json").read_bytes())
    require(hashes["data/ashare/daily/daily-complete.parquet"] == daily["raw"]["daily-complete.parquet"]
            and hashes["data/ashare/daily/2019.parquet"] == daily["years"]["2019"], "daily hash")
    require(fingerprint(hashes) == 'f185a4e115a4adcf2eddd69749c9495209d6f2cdf0a90f079a502c9a29ec5bf1',
            'P2 archive revision changed')
    return hashes


def load_panel(paths, dates):
    panel = pd.read_parquet(m.verify_experiment_file(paths.panel_source, "history.parquet"))
    require(panel.index.unique("date").equals(dates) and panel.index.is_monotonic_increasing
            and panel.index.is_unique, "execution calendar")
    return panel


def plans(paths, panel, dates, *, signals=None):
    ends = signals if signals is not None else dates[~dates.to_period("M").duplicated(keep="last")][:-1]
    require(len(ends) == 72, "expected 72 monthly signals")
    prices = m.load_warmup_ohlca(paths, panel)
    ds = SimpleNamespace(paths=paths, panel=panel, warmup_adj=prices["adj_close"],
                         ohlca_matrices=prices, indices={"000300": pd.read_parquet(paths.index_dir / "000300.parquet")},
                         share_history=m.load_share_history(paths), annual_financials=m.load_annual_financials(paths),
                         trailing_quarterly=m.build_trailing_quarterly(m.load_quarterly_filings(paths)),
                         industries=m.load_industry(paths))
    _, scored = score_months(ds, ends)
    for col in ["end_date_known", "report_date_known", "period_end_known", "classified"]:
        require((scored[col] < scored.date).all(), "non-causal field: " + col)
    result = {}
    for band, score in SCORES.items():
        small = band == "20-50"
        result[band] = build_targets(scored[scored.band == band], score, ends,
                                     buffer_mult=2 if small else 3, holding_bonus=0 if small else .06,
                                     weighting="equal" if small else "score_invvol")
    return result, scored


def panels(paths, panel):
    yield "native", panel
    boundary = m.load_boundary_snapshots(paths)
    alternate, count = m.build_boundary_substituted_panel(panel, boundary)
    require(count == 676652 and boundary.date.nunique() == 144, "boundary coverage")
    yield "bnd_sub", alternate


def composite(ledgers):
    r = pd.concat(ledgers, axis=1)
    require(not r.isna().any().any() and len(r.columns) == 4, "unmatched sleeves")
    daily = r.mean(axis=1)
    equity = CAPITAL * (1 + daily).cumprod()
    return pd.DataFrame({"returns": daily, "equity": equity, "drawdown": equity / equity.cummax() - 1})


def simulate(out, paths, dates):
    panel = load_panel(paths, dates)
    targets, sample = plans(paths, panel, dates)
    sample.to_parquet(out / "signals.parquet", index=False)
    del sample
    rows = [(b, d, c, w) for b, plan in targets.items() for d, basket in plan.items() for c, w in basket.items()]
    pd.DataFrame(rows, columns=["band", "date", "code", "weight"]).to_parquet(out / "targets.parquet", index=False)
    dividends = m.load_cash_dividends(paths)
    for mode, prices in panels(paths, panel):
        returns = {}
        for band, plan in targets.items():
            print(mode, band, flush=True)
            daily, orders, positions = replay(prices, plan, capital=CAPITAL)
            net, taxes = after_tax(prices, daily, orders, dividends)
            stem = out / f"{mode}_{band}"
            orders.to_parquet(stem.with_suffix(".orders.parquet"), index=False)
            positions.to_parquet(stem.with_suffix(".holdings.parquet"), index=False)
            daily.join(net.add_prefix("post_")).to_parquet(stem.with_suffix(".daily.parquet"))
            save(stem.with_suffix(".tax.json"), taxes)
            returns[band] = net["returns"]
        composite(returns).to_parquet(out / f"{mode}.parquet")


def record(trial, kind, detail):
    with connect(DB, write=True) as (db, _):
        if kind == "p2_started":
            pending = db.execute("""SELECT trial FROM events WHERE kind='p2_started' EXCEPT
                                 SELECT trial FROM events WHERE kind IN ('p2_failed','p2_replayed')""").fetchall()
            require(not pending, "unfinished P2 replay")
        append(db, kind, trial, detail)


def run():
    trial = uuid4().hex
    out = OUTPUT / trial
    protocol = dict(family="P2_A01", trial=trial, reference=REFERENCE, capital_per_band=CAPITAL,
                    window=vars(WINDOW), started=datetime.now(timezone.utc).isoformat(),
                    code={p.name: m.sha256_file(p) for p in sorted(Path(__file__).parent.glob("*.py"))},
                    deployable=False, holdout=False)
    print(trial, flush=True)
    record(trial, "p2_started", protocol)
    try:
        out.mkdir(parents=True, exist_ok=False)
        save(out / "protocol.json", protocol)
        paths, dates, _ = archive()
        inputs = manifest(paths)
        save(out / "inputs.json", inputs)
        simulate(out, paths, dates)
        require(inputs == manifest(paths), "input drift")
        archive()
        outputs = {p.name: m.sha256_file(p) for p in out.iterdir()}
        save(out / "replay.json", outputs)
        record(trial, "p2_replayed", {"digest": fingerprint(outputs)})
    except BaseException as exc:
        detail = {"error": type(exc).__name__}
        record(trial, "p2_failed", detail)
        if out.is_dir() and not (out / "failed.json").exists():
            save(out / "failed.json", detail)
        raise
    return out


def main():
    from .p2_audit import verify
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", metavar="RUN", help="重新核算既有批次，不生成目标或成交")
    args = parser.parse_args()
    if args.verify:
        require(len(args.verify) == 32 and all(c in "0123456789abcdef" for c in args.verify), "run id")
        out = OUTPUT / args.verify
    else:
        out = run()
    verify(out)


if __name__ == "__main__":
    main()
