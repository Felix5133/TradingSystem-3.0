"""A01 共用现金回放。只比较预设研究情景。"""
import argparse

import numpy as np
import pandas as pd

from .execution import replay
from .market import ALL_BANDS, load_cash_dividends
from .p2 import CAPITAL, load_panel, save
from .p2_audit import metrics
from .p3_runs import batch, verified, PARENT
from .policy import require
from .reconcile import reconcile
from .tax import after_tax

CASES = {
    "base": {}, "posthoc": {}, "capital_1m": dict(capital=1e6), "capital_5m": dict(capital=5e6),
    "capital_50m": dict(capital=50e6), "double": dict(cost_mult=2.), "thin": dict(adv_cap_ratio=.005),
    "delay1": dict(delay=1), "delay3": dict(delay=3), "delay5": dict(delay=5),
    "joint": dict(delay=5, cost_mult=2., adv_cap_ratio=.005), "phase5": {}, "phase10": {},
}


def combine(targets, dates, delay=0):
    require(not targets.duplicated(["date", "code"]).any(), "ambiguous target")
    require(set(targets.band) == set(ALL_BANDS) and targets.weight.between(0, .05000001).all(), "target bounds")
    weights = targets.groupby(["date", "band"]).weight.sum().unstack()
    require(weights.shape == (72, 4), "incomplete months")
    np.testing.assert_allclose(weights, 1., rtol=0, atol=1e-9)
    return {dates[dates.get_loc(day) + delay]: dict(zip(group.code, group.weight / 4))
            for day, group in targets.groupby("date")}


def attribution(out, panel, daily, orders, holdings, targets):
    labels = pd.read_parquet(PARENT / "signals.parquet", columns=["date", "code", "industry"])
    labels = targets.merge(labels, validate="1:1", on=["date", "code"]).sort_values("date")
    require(len(labels) == len(targets), "unmatched target labels")
    keys = ["date", "code"]
    hold = holdings.set_index(keys)
    value = hold.close * hold.shares
    prior = holdings[holdings.date < daily.index[-1]].copy()
    prior.date = prior.date.map(dict(zip(daily.index[:-1], daily.index[1:])))
    prior = prior.set_index(keys)
    marks = panel.reindex(prior.index)
    ratio = (marks.factor / prior.factor).where(marks.tradable.eq(True) & marks.delisted.eq(False), 1.)
    exact = prior.shares * ratio
    residual = (exact - np.floor(exact + 1e-9)).clip(lower=0.) * prior.close / ratio
    fills = orders[orders.quantity > 0].set_index(keys)
    flow = fills.notional.where(fills.side == "sell", -fills.notional) - fills.costs - fills.tax
    data = pd.concat(dict(value=value, prior=prior.close * prior.shares, flow=flow, residual=residual),
                     axis=1).fillna(0.).reset_index().sort_values("date")
    data["pnl"] = data.value - data.prior + data.flow + data.residual
    data = pd.merge_asof(data, labels, by="code", on="date", allow_exact_matches=False)
    require(not data.band.isna().any(), "missing attribution")
    data["exposure"] = data.value / data.date.map(daily.equity)
    pnl = data.groupby("date").pnl.sum().reindex(daily.index, fill_value=0.)
    np.testing.assert_allclose(pnl, daily.equity.diff().fillna(0.), rtol=0, atol=1e-5)
    for key in ("band", "industry"):
        series = data.groupby(["date", key])[["pnl", "exposure"]].sum()
        summary = series.groupby(level=1).agg(pnl=("pnl", "sum"), peak=("exposure", "max"),
                                              mean=("exposure", "sum"))
        summary["mean"] /= len(daily) - 1
        summary.to_csv(out / (key + ".csv"))
        series.to_parquet(out / (key + ".parquet"))
    month = (1 + daily.returns.iloc[1:]).resample("ME").prod() - 1
    month.to_csv(out / "monthly.csv")
    return dict(ex_best3=float((1 + month.nsmallest(len(month)-3)).prod()-1),
                ex_worst3=float((1 + month.nlargest(len(month)-3)).prod()-1))


def scenario(out, name, panel, dividends, targets, dates, *, delay=0, capital=CAPITAL,
             cost_mult=1., adv_cap_ratio=.01):
    cash_tax = name != "posthoc"
    daily, orders, holdings = replay(panel, combine(targets, dates, delay), capital=capital,
                                     cost_mult=cost_mult, adv_cap_ratio=adv_cap_ratio,
                                     cash_dividends=dividends if cash_tax else None)
    if not cash_tax:
        net, _ = after_tax(panel, daily, orders, dividends)
        daily = daily.join(net.add_prefix("post_"))
    audit = reconcile(panel, orders, holdings, daily, dividends, capital, cash_tax=cash_tax, cost_mult=cost_mult)
    for suffix, frame in (("daily", daily), ("orders", orders), ("holdings", holdings)):
        frame.to_parquet(out / f"{name}.{suffix}.parquet", index=suffix == "daily")
    results = dict(case=name, **metrics(daily if cash_tax else net),
                   fees=float(daily.costs.sum()), tax=float(daily.tax.sum() if cash_tax else net.tax.sum()),
                   cash_min=float(daily.cash.min()), exposure=float((1-daily.cash/daily.equity).iloc[1:].mean()),
                   writeoff=float(daily.writeoff.sum()), attempts=len(orders), fills=int(orders.quantity.gt(0).sum()),
                   partial=int(orders.status.eq("partial").sum()), cash_reject=int(orders.status.eq("cash").sum()),
                   max_error=float((daily.equity - audit.equity).abs().max()))
    if name == "base":
        save(out / "trimmed.json", attribution(out, panel, daily, orders, holdings, targets))
    return results


def run(phases):
    with batch("equities", ["p3", "execution", "tax", "reconcile"], phases=phases, cases=CASES) as (out, paths, dates):
        phase_dir = verified(phases, "phases")
        panel = load_panel(paths, dates)
        dividends = load_cash_dividends(paths)
        base = pd.read_parquet(PARENT / "targets.parquet")
        rows = []
        for name, kwargs in CASES.items():
            targets = pd.read_parquet(phase_dir / (name + ".parquet")) if name.startswith("phase") else base
            row = scenario(out, name, panel, dividends, targets, dates, **kwargs)
            print(name, row["annual"], flush=True)
            rows.append(row)
        pd.DataFrame(rows).to_csv(out / "summary.csv", index=False)
        verified(phases, "phases")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phases")
    run(parser.parse_args().phases)
