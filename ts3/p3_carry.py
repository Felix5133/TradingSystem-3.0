"""C01 既有 Slow 成交路径逐时核账，只用已看 16 个月。"""
import io
import numpy as np
import pandas as pd

from .catalog import checked
from .ledger import connect
from .market import verify_experiment_file
from .policy import require, require_research, Window

SPOT = "5fcf4bb37158446db5539efd9a20944e"
MARK = "d843b92fc7804d5483985494cf408649"
SLOW = "33eb7e6186464181a64c6166d2857d5c"


def load(root, symbol):
    require_research(Window("crypto", symbol, "2024-01-01", "2025-04-30"))
    with connect() as (_, registry):
        revisions = {i["path"]: i["revision"] for i in registry["snapshot"]["inputs"]}
    paths = {key: root / "experiments" / key for key in (SPOT, MARK, SLOW)}
    data = []
    for month in pd.period_range("2024-01", "2025-04", freq="M").astype(str):
        stem = f"{symbol}-1h-{month}"
        name = f"data/processed/{stem}.parquet"
        df = pd.read_parquet(io.BytesIO(checked(root, name, revisions[name])))
        for key, prefix in [(SPOT, "spot"), (MARK, "mark")]:
            path = verify_experiment_file(paths[key], stem + ".zip")
            bars = pd.read_csv(path, header=None if key == SPOT else 0)
            unit = "us" if key == SPOT and month >= "2025-01" else "ms"
            times = pd.to_datetime(bars.iloc[:, 0], unit=unit, utc=True)
            require(df.index.equals(pd.DatetimeIndex(times)), "leg timeline mismatch")
            for i, field in [(1, "open"), (2, "high"), (4, "close")]:
                df[prefix + "_" + field] = bars.iloc[:, i].to_numpy(float)
        data.append(df)
    frame = pd.concat(data)
    prior = pd.read_parquet(verify_experiment_file(paths[SLOW], symbol + "-2024-01-slow.parquet"))
    require(frame.index.equals(prior.index) and len(frame) == 11664, "missing hours")
    require(np.array_equal(frame.funding.notna(), frame.index.hour % 8 == 0), "funding grid")
    return frame, prior


def reconstruct(bars, qty, multiplier=1.):
    old = qty.shift(fill_value=0.)
    change = qty - old
    funding = old * bars.mark_open * bars.funding.fillna(0.)
    costs = change.abs() * (bars.open + bars.spot_open) * .00075 * multiplier
    closing = qty.iloc[-1] * (bars.close.iloc[-1] + bars.spot_close.iloc[-1]) * .00075 * multiplier
    cash = 10000. + (funding + change * (bars.open - bars.spot_open) - costs).cumsum()
    locked = (-change.clip(upper=0) * bars.spot_open).rolling(24, min_periods=1).sum()
    before = cash.shift(fill_value=10000.) + funding - locked - change.clip(upper=0) * bars.spot_open
    equity = cash + qty * (bars.spot_close - bars.mark_close)
    equity.iloc[-1] += qty.iloc[-1] * (bars.mark_close.iloc[-1] - bars.close.iloc[-1]) - closing
    costs.iloc[-1] += closing
    out = pd.DataFrame(dict(equity=equity, funding=funding, costs=costs, locked=locked))
    for field, scale in [("reserve", 1.05), ("up50", 1.575)]:
        out[field] = np.minimum(before - old * bars.mark_open * scale, cash - locked - qty * bars.mark_high * scale)
    return out


def carry(out, root):
    rows = []
    for symbol in ("BTCUSDT", "ETHUSDT"):
        bars, prior = load(root, symbol)
        q = prior.qty
        change = q.diff().fillna(q)
        require(((change == 0) | prior.request.shift(2).notna()).all(), "unexpected fill")
        for multiple in (1, 2):
            ledger = reconstruct(bars, q, multiple)
            if multiple == 1:
                np.testing.assert_allclose(ledger, prior[ledger.columns], atol=1e-7, rtol=0, equal_nan=False)
            # 任一腿延迟至下一小时，按同一数量补齐，孤立测度价格与跨结算损失。
            lag_spot = change * (bars.spot_open - bars.spot_open.shift(-1))
            lag_short = change * (bars.open.shift(-1) - bars.open
                                  - bars.mark_open.shift(-1) * bars.funding.shift(-1).fillna(0.))
            ledger.to_parquet(out / f"{symbol}_{multiple}.parquet")
            rows.append(dict(symbol=symbol, cost_mult=multiple, net=ledger.equity.iloc[-1]/10000 - 1,
                             funding=ledger.funding.sum(), fees=ledger.costs.sum(),
                             min_buffer=ledger.reserve.min(), min_buffer_up50=ledger.up50.min(),
                             worst_spot_delay=lag_spot.min(), worst_short_delay=lag_short.min()))
        bars2, prior2 = load(root, symbol)
        require(bars2.equals(bars) and prior2.equals(prior), "changed carry data")
    pd.DataFrame(rows).to_csv(out / "carry.csv", index=False)
