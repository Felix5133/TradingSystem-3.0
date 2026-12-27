"""独立重建分档账户，分别对齐 2.0 原生和月界替换基准。"""
import json
from uuid import uuid4

import numpy as np
import pandas as pd

from .catalog import fingerprint
from .ledger import connect
from .market import (ALL_BANDS, load_cash_dividends, sha256_file, verify_experiment_file)
from .policy import require
from .reconcile import reconcile


def metrics(daily):
    values = daily.iloc[1:]
    returns = values.returns
    return dict(annual=float(np.prod(1 + returns) ** (242 / len(returns)) - 1),
                sharpe=float(returns.mean() * np.sqrt(242) / returns.std(ddof=1)),
                max_dd=float(daily.drawdown.min()), net=float(daily.equity.iloc[-1] / daily.equity.iloc[0] - 1))


def check_files(out):
    hashes = json.loads((out / "replay.json").read_bytes())
    with connect() as (db, _):
        [row] = db.execute("SELECT body FROM events WHERE trial=? AND kind='p2_replayed'", (out.name,)).fetchall()
        require(json.loads(row[0])["digest"] == fingerprint(hashes), "manifest mismatch")
    for name, expected in hashes.items():
        require(sha256_file(out / name) == expected, "changed " + name)
    return hashes


def compare_reference(actual, reference):
    require(actual.index.equals(reference.index), "reference calendar")
    cols = ["returns", "equity", "drawdown"]
    a, b = actual[cols].to_numpy(), reference[cols].to_numpy()
    require(np.isfinite(a).all() and np.array_equal(a, b), "reference path differs")
    return float(np.abs(a - b).max())


def evaluate(out):
    from .p2 import CAPITAL, archive, load_panel, manifest, panels

    hashes = check_files(out)
    paths, dates, reference = archive()
    inputs = json.loads((out / "inputs.json").read_bytes())
    require(manifest(paths) == inputs, "archive drift")
    expected = pd.read_parquet(verify_experiment_file(reference, "daily.parquet"))
    stats = pd.read_csv(verify_experiment_file(reference, "quote_reconcile_portfolio_impact.csv"),
                        index_col="portfolio_line")
    panel = load_panel(paths, dates)
    dividends = load_cash_dividends(paths)
    targets = pd.read_parquet(out / "targets.parquet")
    weights = targets.groupby(["band", "date"]).weight
    require(not targets.duplicated(["band", "date", "code"]).any() and weights.ngroups == 288
            and targets.weight.between(0., .05000001).all(), "invalid targets")
    np.testing.assert_allclose(weights.sum(), 1, rtol=0, atol=1e-9)
    report = {}
    for mode, prices in panels(paths, panel):
        results = {}
        independent = []
        for band in ALL_BANDS:
            stem = out / (mode + "_" + band)
            daily, orders, holdings = [pd.read_parquet(stem.with_suffix("." + k + ".parquet"))
                                       for k in ("daily", "orders", "holdings")]
            signals = targets.loc[targets.band == band, "date"].drop_duplicates()
            require(orders.signal_date.isin(signals).all(), "orphan order")
            audit = reconcile(prices, orders, holdings, daily, dividends, CAPITAL)
            independent.append(audit.post_returns.to_numpy())
            result = metrics(daily.filter(regex="^post_").rename(columns=lambda c: c[5:]))
            for name in ("annual", "sharpe", "max_dd"):
                require(abs(result[name] - stats.loc[band, mode + "_" + name]) < 1e-10, band + " " + name)
            results[band] = dict(**result, orders=len(orders), fills=int(orders.quantity.gt(0).sum()),
                                 tax=float(daily.post_tax.sum()), costs=float(daily.costs.sum()),
                                 writeoff=float(daily.writeoff.sum()), ending_cash=float(daily.cash.iloc[-1]),
                                 max_cash_error=float((daily.cash - audit.cash).abs().max()),
                                 max_equity_error=float((daily.post_equity - audit.post_equity).abs().max()))
        combo = pd.read_parquet(out / (mode + ".parquet"))
        reconstructed = np.mean(independent, axis=0)
        np.testing.assert_allclose(combo.returns, reconstructed, atol=1e-10, rtol=0)
        np.testing.assert_allclose(combo.equity, CAPITAL * np.cumprod(1 + reconstructed), atol=1e-5, rtol=0)
        key = "all4_long/" + ("panel_native" if mode == "native" else "boundary_sub")
        ref = expected[expected.strategy == key].set_index("date")
        error = compare_reference(combo, ref)
        report[mode] = dict(**metrics(combo), rows=len(combo), max_reference_error=error,
                            ending_equity=float(combo.equity.iloc[-1]), bands=results)
    require(check_files(out) == hashes and manifest(paths) == inputs, "verification drift")
    archive()
    return report


def verify(out):
    from .p2 import record, save
    audit_id = uuid4().hex
    require(out.is_dir() and out.resolve() == out, "invalid run")
    record(out.name, "p2_auditing", {"audit_id": audit_id})
    try:
        report = evaluate(out)
        save(out / f"audit_{audit_id}.json", report)
        record(out.name, "p2_verified", {"audit_id": audit_id, "digest": fingerprint(report)})
    except BaseException as exc:
        record(out.name, "p2_audit_failed", {"audit_id": audit_id, "error": type(exc).__name__})
        raise
    print(out.name, audit_id, report["native"]["ending_equity"], "verified", flush=True)
