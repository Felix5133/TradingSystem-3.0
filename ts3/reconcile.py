"""仅从行情、成交和分红重建逐日资产，不调用撮合或策略记账函数。"""
from collections import defaultdict, deque
from math import floor

import numpy as np
import pandas as pd

from .policy import require


def fifo_tax(panel, fills, dividends, dates, by_sale=None):
    # 把股份换成不随复权变化的单位。每单位累计分红，卖出时扣除建仓前累计值。
    codes = set(fills.code)
    events = dividends[dividends.code.isin(codes) & dividends.ex_date.isin(dates)]
    keys = pd.MultiIndex.from_arrays([events.ex_date, events.code], names=["date", "code"])
    factors = panel.factor.reindex(keys).to_numpy()
    timeline = [(d, 0, c, v, f) for d, c, v, f in zip(events.ex_date, events.code, events.div_per_share, factors)]
    for row in fills.itertuples():
        timeline.append((row.date, 1 if row.side == "sell" else 2, row.code, row.quantity, row.factor))
    totals, lots, taxes = defaultdict(float), defaultdict(deque), defaultdict(float)
    for day, action, code, qty, factor in sorted(timeline):
        if not lots[code] and action == 0:
            continue
        if not np.isfinite(factor) or factor <= 0:
            previous = panel.factor.xs(code, level="code").loc[:day].dropna()
            require(len(previous) > 0, "missing dividend adjustment")
            factor = previous.iloc[-1]
        if action == 0:
            totals[code] += qty * factor
        elif action == 2:
            lots[code].append([day, qty / factor, totals[code]])
        else:
            units = qty / factor
            while units * factor > 1e-6:
                require(bool(lots[code]), "sale exceeds tax lots")
                bought, balance, base = lots[code][0]
                taken = min(units, balance)
                age = (day - bought).days
                require(age > 0, "same-day sale")
                rate = .20 if age <= 30 else .10 if age <= 365 else 0.
                charge = taken * (totals[code] - base) * rate
                taxes[day] += charge
                if by_sale is not None:
                    by_sale[day, code] += charge
                units -= taken
                if (balance - taken) * factor <= 1e-6:
                    lots[code].popleft()
                else:
                    lots[code][0][1] -= taken
    return np.array([taxes[d] for d in dates])


def audit_orders(panel, orders, dates, cost_mult=1.):
    require(orders.date.isin(dates).all() and orders.signal_date.isin(dates).all()
            and (orders.signal_date < orders.date).all(), "invalid execution date")
    require(not orders.duplicated(["date", "code"]).any() and orders.side.isin(["buy", "sell"]).all(),
            "duplicate or invalid order")
    require((orders.quantity >= 0).all() and (orders.quantity % 1 == 0).all(), "invalid quantity")
    require(orders.status.isin(["partial", "filled", "cash", "lot", "halt", "capacity",
                                "limit_up", "limit_down"]).all(), "unknown order status")
    if "requested" in orders:
        residual = (orders.requested - orders.quantity).mask(orders.status == "lot", 0)
        require((orders.requested > 0).all() and (orders.remaining == residual).all()
                and (residual >= 0).all(), "order quantity mismatch")
    filled = orders.quantity > 0
    require(filled.equals(orders.status.isin(["filled", "partial"])), "fill status")
    fees = ["commission", "transfer", "stamp", "impact"]
    require((orders.loc[~filled, ["costs", "notional", *fees]] == 0).all().all(), "unfilled cash flow")
    trades = orders.loc[filled].join(panel, on=["date", "code"], validate="m:1")
    require((trades.tradable.eq(True) & trades.delisted.eq(False) & (trades.price > 0)
             & trades.price.eq(trades.open)).all(), "invalid open fill")
    sell = trades.side.eq("sell")
    rate = np.where(trades.code.str.startswith("68") |
                    (trades.code.str.startswith("30") & (trades.date >= "2020-08-24")), .2,
                    np.where(trades.st, .05, .1))
    limit = np.floor(trades.pre_close * (1 + np.where(sell, -rate, rate)) * 100 + .50000001) / 100
    require(np.where(sell, trades.price > limit + 1e-7, trades.price < limit - 1e-7).all(), "limit fill")
    value = trades.price * trades.quantity
    expected = np.column_stack([np.maximum(5, .0003 * value) * cost_mult,
                                value * np.where(trades.date < "2022-04-29", .00002, .00001),
                                value * sell * np.where(trades.date < "2023-08-28", .001, .0005),
                                .0005 * value * cost_mult])
    np.testing.assert_allclose(trades[fees], expected, rtol=0, atol=1e-8)
    np.testing.assert_allclose(trades.costs, expected.sum(axis=1), rtol=0, atol=1e-8)
    np.testing.assert_allclose(trades.notional, value, rtol=0, atol=1e-8)
    return trades


def reconcile(panel, orders, holdings, daily, dividends, initial, *, cash_tax=False, cost_mult=1.):
    dates = daily.index
    require(dates.equals(panel.index.unique("date")) and dates.is_unique, "ledger dates")
    trades = audit_orders(panel, orders, dates, cost_mult)
    sales = defaultdict(float)
    taxes = fifo_tax(panel, trades, dividends, dates, sales)
    if cash_tax:
        np.testing.assert_allclose(orders.tax, [sales[r.date, r.code] for r in orders.itertuples()],
                                   rtol=0, atol=1e-6, equal_nan=False)
    changes = defaultdict(dict)
    for t in trades.itertuples():
        changes[t.date][t.code] = t
    require(not holdings.duplicated(["date", "code"]).any() and holdings.date.isin(dates).all(), "holdings keys")
    reported = defaultdict(dict)
    for h in holdings.itertuples():
        reported[h.date][h.code] = h
    # 报价键只从成交重建。保留上一日头寸，即使报告遗漏该证券也能检测。
    ids = {s: i for i, s in enumerate(panel.index.levels[1])}
    days, codes = panel.index.codes
    offsets = np.r_[np.flatnonzero(np.r_[True, np.diff(days) != 0]), len(panel)]
    index = np.empty(len(ids), dtype=int)
    close, factor, active, gone = (panel[k].to_numpy() for k in ["close", "factor", "tradable", "delisted"])
    book = {}
    cash = previous = initial
    rows = []
    for n, day in enumerate(dates):
        start, end = offsets[n:n+2]
        index.fill(-1)
        index[codes[start:end]] = np.arange(start, end)
        losses = fee = notional = 0.
        for code in sorted(book.keys() | changes[day].keys()):
            loc = index[ids[code]]
            qty, mark, adj, misses = book.get(code, (0, 0., 1., 0))
            if loc < 0 or not active[loc] or gone[loc] or not (close[loc] > 0):
                require(code not in changes[day], "missing mark on trade")
                if (loc >= 0 and gone[loc]) or misses >= 60:
                    losses += qty * mark
                    del book[code]
                else:
                    book[code] = (qty, mark, adj, misses + 1)
                continue
            ratio = factor[loc] / adj
            exact = qty * ratio
            qty = floor(exact + 1e-9)
            cash += max(0., exact - qty) * (mark / ratio)
            t = changes[day].get(code)
            if t:
                delta = t.quantity if t.side == "buy" else -t.quantity
                if delta != -qty:
                    require(t.quantity >= 200 if code.startswith("68") else t.quantity % 100 == 0, "lot")
                qty += delta
                require(qty >= 0, "oversold")
                cash -= delta * t.open + t.costs
                fee += t.costs
                notional += t.notional
            if qty:
                book[code] = (qty, close[loc], factor[loc], 0)
            else:
                book.pop(code, None)
        require(book.keys() == reported[day].keys(), f"inventory mismatch {day}")
        for code, state in book.items():
            h = reported[day][code]
            require(state == (h.shares, h.close, h.factor, h.stale), f"position {day} {code}")
        if cash_tax:
            cash -= taxes[n]
        require(cash >= -1e-5, "negative cash")
        equity = cash + sum(q * p for q, p, _, _ in book.values())
        rows.append((cash, equity, fee, losses, notional / previous, len(book),
                     sum(s > 0 for _, _, _, s in book.values()), (equity - previous) / previous))
        previous = equity
    audit = pd.DataFrame(rows, index=dates, columns=["cash", "equity", "costs", "writeoff",
                                                      "turnover", "positions", "stale", "returns"])
    audit["drawdown"] = audit.equity / audit.equity.cummax() - 1
    if cash_tax:
        audit["tax"] = taxes
    else:
        audit["post_tax"] = taxes
        audit["post_returns"] = audit.returns - taxes / audit.equity.shift(fill_value=initial)
        audit["post_equity"] = initial * (1 + audit.post_returns).cumprod()
        audit["post_drawdown"] = audit.post_equity / audit.post_equity.cummax() - 1
        audit["post_cash"] = audit.cash * audit.post_equity / audit.equity
        audit["post_turnover"] = audit.turnover
        audit["post_costs"] = audit.costs + taxes
    require(set(daily.columns) == set(audit.columns), "unexpected ledger columns")
    for col in audit:
        tol = 1e-10 if col.endswith(("returns", "turnover", "drawdown")) else 1e-5
        np.testing.assert_allclose(audit[col], daily[col], rtol=0, atol=tol, equal_nan=False, err_msg=col)
    return audit
