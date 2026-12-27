"""P5 规范化输入适配器。组合参数、成交、独立复核及数值门槛来自冻结模块。"""
import io
from types import SimpleNamespace

import numpy as np
import pandas as pd

from .catalog import sha
from .execution import replay
from .factors import (MIN_ADV_CNY, compute_price_and_gap_features, compute_ivol_vectorized,
                      compute_roe_stability, compute_micro_ohlcv_features, attach_orthogonal_scores)
from .market import ALL_BANDS, asof_attach, bucket_market_cap, build_trailing_quarterly
from .p2 import SCORES
from .p5_custody import DEMO, PARTS
from .policy import require
from .portfolio import build_targets
from .rc1 import CAPITAL, COSTS, MONTHS, contract, gate
from .reconcile import reconcile


def dataset(payload, dates):
    require(set(payload) == set(PARTS), "unexpected tables")
    tables = {name: pd.read_parquet(io.BytesIO(data)) for name, data in payload.items()}
    bars = tables["bars"].set_index(["date", "code"], verify_integrity=True).sort_index()
    benchmark = tables["benchmark"].set_index("date", verify_integrity=True)
    require(bars.index.unique("date").equals(dates) and benchmark.index.equals(dates), "calendar gap")
    require((benchmark.close > 0).all() and np.isfinite(benchmark.close).all(), "invalid benchmark")
    for col in ("tradable", "st", "delisted"):
        require(bars[col].dtype == bool, "invalid trading flag")
    active = bars.tradable
    prices = bars.loc[active, ["open", "high", "low", "close", "factor", "amount", "pre_close"]]
    require(np.isfinite(prices).all().all() and (prices > 0).all().all()
            and prices.open.between(prices.low, prices.high).all()
            and prices.close.between(prices.low, prices.high).all()
            and not bars.loc[active, "delisted"].any(), "invalid quote")
    matrices = {key: bars[key].where(active).unstack() for key in ("open", "close", "amount", "pre_close")}
    adjusted = (bars.close * bars.factor).where(active).unstack()
    matrices["adj_close"] = adjusted
    years = tables["annual"]
    shares = tables["shares"]
    require((shares.shares > 0).all() and (shares.end_date <= shares.available_date).all(), "share history")
    require((years.available_date >= pd.to_datetime((years.report_date.dt.year + 2).astype(str) + "-05-01")).all(),
            "annual embargo")
    div = tables["dividends"]
    require(not div.duplicated(["code", "ex_date"]).any() and (div.div_per_share >= 0).all()
            and np.isfinite(div.div_per_share).all(), "invalid dividends")
    return SimpleNamespace(panel=bars, warmup_adj=adjusted, indices={"000300": benchmark},
                           ohlca_matrices=matrices, share_history=shares, annual_financials=years,
                           industries=tables["industries"], dividends=div,
                           trailing_quarterly=build_trailing_quarterly(tables["quarters"]))


def score_delivery(
    ds,
    signal_dates: pd.DatetimeIndex,
    *,
    bands: tuple[str, ...] = ALL_BANDS,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """对齐 RC1 score_months，只将写死年份的磁盘读取替换为本批次日线。"""
    ohlca = ds.ohlca_matrices
    feats = compute_price_and_gap_features(
        ohlca["adj_close"], ohlca["amount"], ohlca["open"], ohlca["pre_close"], signal_dates
    )
    raw_sig = ds.panel.loc[(signal_dates, slice(None)), ["close", "tradable", "st"]]
    frame = raw_sig.join(feats).reset_index()

    frame = asof_attach(frame, ds.share_history, "end_date", ["shares"])
    frame["mv"] = frame["shares"] * frame["close"]
    frame["band"] = bucket_market_cap(frame["mv"])
    frame = asof_attach(
        frame, ds.annual_financials, "report_date", ["roe", "ocfps", "eps", "bps", "profit"]
    )
    age = (frame["date"] - frame["report_date"]).dt.days
    frame["liquid"] = (
        frame["tradable"]
        & ~frame["st"]
        & frame["band"].notna()
        & frame["vol"].notna()
        & frame["impact"].notna()
        & frame["adv"].ge(MIN_ADV_CNY)
    )
    fin_cols = ["roe", "ocfps", "eps", "bps", "profit"]
    frame["eligible"] = (
        frame["liquid"]
        & age.between(1, 1095)
        & frame["bps"].gt(0)
        & np.isfinite(frame[fin_cols]).all(axis=1)
    )
    scoped = frame.loc[frame["eligible"] & frame["band"].isin(bands)].copy()
    ind_right = ds.industries[["code", "available_date", "industry"]].rename(
        columns={"available_date": "classified"}
    )
    vintages = ind_right[["classified"]].drop_duplicates().sort_values("classified")
    attached = asof_attach(scoped, ds.trailing_quarterly, "period_end", ["q_profit", "q_cash", "q_book", "q_roe"])
    table = pd.merge_asof(
        attached.sort_values("date"),
        vintages,
        left_on="date",
        right_on="classified",
        allow_exact_matches=False,
    ).merge(ind_right, on=["classified", "code"], how="left", validate="m:1")

    table["q_age"] = (table["date"] - table["period_end"]).dt.days
    table["industry_age"] = (table["date"] - table["classified"]).dt.days
    table["has_quarter"] = (
        table["q_age"].between(1, 730)
        & table["q_book"].gt(0)
        & np.isfinite(table[["q_profit", "q_cash", "q_book"]]).all(axis=1)
    )
    table["has_sector"] = table["industry"].notna() & table["industry_age"].between(1, 365)
    table["matched"] = table["has_sector"] & table["has_quarter"]

    sample = table.loc[table["matched"]].copy()
    if (sample["classified"] >= sample["date"]).any() or (sample["period_end_known"] >= sample["date"]).any():
        raise ValueError("point-in-time causality violation in TS2 equity panel")

    ivol_df = compute_ivol_vectorized(ds.warmup_adj, ds.indices["000300"]["close"], sample)
    sample = sample.merge(ivol_df, on=["date", "code"], how="left", validate="1:1")
    sample["ivol_clean"] = sample["ivol"].combine_first(sample["vol"])

    sample["raw_roe_stability"] = compute_roe_stability(sample[["date", "code"]], ds.trailing_quarterly)
    quotes = ds.panel.loc[ds.panel.tradable & ds.panel.index.get_level_values("code").isin(sample.code)]
    ohlcv_complete = {k: quotes[k].unstack() for k in ("open", "high", "low", "close")}
    micro_df = compute_micro_ohlcv_features(ohlcv_complete, ohlca, sample)
    sample = sample.merge(micro_df, on=["date", "code"], how="left", validate="1:1")

    scored = attach_orthogonal_scores(sample)
    return table, scored


def targets_for(ds, signals):
    _, scored = score_delivery(ds, signals)
    for col in ("end_date_known", "report_date_known", "period_end_known", "classified"):
        require((scored[col] < scored.date).all(), "future field " + col)
    targets = {day: {} for day in signals}
    weights_by_band = contract()["target_by_band"]
    for band, score in SCORES.items():
        small = band == "20-50"
        plan = build_targets(scored[scored.band == band], score, signals,
                             buffer_mult=2 if small else 3, holding_bonus=0 if small else .06,
                             weighting="equal" if small else "score_invvol")
        for day, weights in plan.items():
            require(len(weights) >= 30 and not targets[day].keys() & weights.keys(), "invalid band")
            targets[day].update({c: w * weights_by_band[band] for c, w in weights.items()})
    for weights in targets.values():
        require(abs(sum(weights.values()) - 1) <= 1e-9 and min(weights.values()) >= 0
                and max(weights.values()) <= contract()["stock_weight_cap_at_target"] + 1e-10, "weight limits")
    return targets


def evaluate(payload, warmup, sessions):
    ds = dataset(payload, warmup.append(sessions))
    ends = sessions[~sessions.to_period("M").duplicated(keep="last")]
    signals = warmup[-1:].append(ends[:-1])
    require(len(signals) == MONTHS, "signal count")
    targets = targets_for(ds, signals)
    # 锚点仅用于生成首笔目标，预热期没有持仓或收益。
    panel = ds.panel.loc[warmup[-1]:]
    paths, counts = {}, {}
    for name, mult in COSTS.items():
        daily, orders, holdings = replay(panel, targets, capital=CAPITAL, cost_mult=mult,
                                         cash_dividends=ds.dividends)
        require(daily.equity.iloc[0] == daily.cash.iloc[0] == CAPITAL
                and daily.cash.min() >= 0 and daily.index[1:].equals(sessions), "account invariant")
        require(orders.signal_date.isin(signals).all() and (orders.date > orders.signal_date).all(),
                "invalid execution time")
        audit = reconcile(panel, orders, holdings, daily, ds.dividends, CAPITAL, cash_tax=True, cost_mult=mult)
        paths[name] = daily.returns.iloc[1:]
        hashes = {k: sha(frame.to_parquet()) for k, frame in (
            ("orders", orders), ("holdings", holdings), ("daily", daily), ("audit", audit))}
        counts[name] = dict(fills=int(orders.quantity.gt(0).sum()), days=len(audit)-1, sha256=hashes)
    result = gate(paths, sessions, start_month=str(sessions[0].to_period("M")), reconciled=True)
    return dict(mode=DEMO, simulation_only=True, signal_months=len(targets), checks=counts, **result)
