"""A04/A05 指数压力代理与 C01 既有成交核算，均无准入权限。"""
import argparse
import io

import numpy as np
import pandas as pd

from .catalog import checked
from .p2 import CAPITAL
from .p2_audit import metrics
from .p3_carry import carry
from .p3_runs import batch, verified
from .policy import require

INDICES = {"IM": ("000852", "154e9d28b2ea916dc4eb0bf56e77095f83c2d876e858e1cf969c20405b030342"),
           "IC": ("000905", "c244ac4205ce53cf15db432aa62d502ca3df0f661f133ac380cadbe616a3fe1c")}


def proxy(r, px, guard=False, pressure=False, hedge=True):
    """按月末前一交易日信息定手数，月末收盘调整，下一交易日产生损益。"""
    require(r.index.equals(px.index) and np.isfinite(px).all().all() and (px > 0).all().all(), "index gaps")
    market = px.pct_change(fill_method=None)
    beta = (r.rolling(60).cov(market, pairwise=False) / market.rolling(60).var()).shift()
    corr = r.rolling(60).corr(market, pairwise=False).shift()
    prices = px.to_numpy()
    balance = CAPITAL
    lots = np.zeros(2)
    margin = .25 if pressure else .15
    carry = np.array([.06, .045]) * (2 if pressure else 1)
    exposure = .8
    rows = [(balance, 0., 0., 0., 0., 0., 0., 0.)]
    for i in range(1, len(px)):
        prior = balance
        prev = prices[i-1] * 200
        nominal = lots * prev
        stock = prior * exposure * r.iloc[i].mean()
        short = lots @ (prev - prices[i] * 200)
        drag = nominal @ carry / 242
        balance += stock + short - drag
        cost = 0.
        if i == len(px)-1 or px.index[i].month != px.index[i+1].month:
            fractured = guard and (corr.iloc[i] < .75).any()
            new_exp = .60 if fractured else .80
            target = beta.iloc[i].fillna(1.).clip(.5, 1.25).to_numpy()
            desired = np.rint(prior * new_exp * .5 * target / prev) if hedge else np.zeros(2)
            maximum = np.floor(prior * (1-new_exp) * .45 / (prev * margin))
            new = np.minimum(desired, maximum) if i < len(px)-1 else np.zeros(2)
            cost = np.abs(new-lots) @ (prices[i]*200) * .0005 + abs(exposure-new_exp)*balance*.0015
            balance -= cost
            lots, exposure = new, new_exp
        require(balance > 0, "proxy exhausted")
        used = lots @ (prices[i] * 200) * margin
        rows.append((balance, balance/prior-1, *lots, used, balance*(1-exposure)-used, drag, cost))
    result = pd.DataFrame(rows, index=r.index, columns=["equity", "returns", "IM", "IC", "margin", "free", "drag", "fees"])
    result["drawdown"] = result.equity / result.equity.cummax() - 1
    return result


def run(equities):
    with batch("diagnostics", ["p3_risk", "p3_carry"], equities=equities) as (out, paths, dates):
        parent = verified(equities, "equities")
        account = pd.read_parquet(parent / "base.daily.parquet")
        pnl = pd.read_parquet(parent / "band.parquet").pnl.unstack().reindex(dates, fill_value=0.)
        sleeves = pd.DataFrame({"IM": pnl["20-50"] + pnl["50-100"], "IC": pnl["100-200"] + pnl["200-500"]})
        r = sleeves.div(account.equity.shift(fill_value=CAPITAL), axis=0) * 2
        np.testing.assert_allclose(r.mean(axis=1), account.returns, atol=1e-10, rtol=0)
        quotes = {}
        for leg, (code, digest) in INDICES.items():
            quotes[leg] = pd.read_parquet(io.BytesIO(checked(paths.index_dir, code+".parquet", digest))).close
        px = pd.DataFrame(quotes).reindex(dates)
        results = []
        for name, settings in [("stock80", dict(hedge=False)), ("A04", {}), ("A05", dict(guard=True)),
                               ("A04_stress", dict(pressure=True)), ("A05_stress", dict(guard=True, pressure=True))]:
            ledger = proxy(r, px, **settings)
            ledger.to_parquet(out / (name+".parquet"))
            results.append(dict(case=name, **metrics(ledger), margin_deficits=int((ledger.free < 0).sum()),
                                worst_divergence=float(ledger.returns[(r.mean(axis=1)<0) &
                                                                      (px.pct_change().mean(axis=1)>0)].min())))
        pd.DataFrame(results).to_csv(out / "proxies.csv", index=False)
        carry(out, paths.daily_dir.parent.parents[1])
        for code, digest in INDICES.values():
            checked(paths.index_dir, code+".parquet", digest)
        verified(equities, "equities")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("equities")
    run(parser.parse_args().equities)
