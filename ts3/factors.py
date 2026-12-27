"""四档月频因子，复现 2.0 的截面排序与时点口径。"""
from __future__ import annotations

from math import log
import warnings

import numpy as np
import pandas as pd

from .market import ALL_BANDS, asof_attach, bucket_market_cap, load_complete_ohlcv

FINANCIAL_INDUSTRIES = {"金融"}
MIN_ADV_CNY = 10_000_000.0


def group_pct_rank(
    df: pd.DataFrame,
    series: pd.Series,
    group_cols: tuple[str, ...] = ("date", "band", "industry"),
) -> pd.Series:
    """Compute within-group cross-sectional percentile rank in (0, 1]."""
    return series.groupby([df[k] for k in group_cols], observed=True).rank(pct=True)


def cross_sectional_orthogonalize(
    df: pd.DataFrame,
    target_col: str,
    control_cols: tuple[str, ...],
    slice_cols: tuple[str, ...] = ("date", "band"),
) -> pd.Series:
    """Residualize `target_col` against `control_cols` independently within each `(date, band)` slice.

    Strictly cross-sectional: date t residuals never read any observation from date t' != t.
    """
    result = pd.Series(np.nan, index=df.index, dtype=float)
    for _, grp in df.groupby(list(slice_cols), observed=True):
        cols = [target_col, *control_cols]
        sub = grp[cols].dropna()
        if len(sub) < len(control_cols) + 5:
            continue
        y = sub[target_col].to_numpy(dtype=float)
        x = np.column_stack([np.ones(len(sub), dtype=float), sub[list(control_cols)].to_numpy(dtype=float)])
        coef, _, _, _ = np.linalg.lstsq(x, y, rcond=None)
        result.loc[sub.index] = y - x @ coef
    return result


def orthogonalize_and_rank(
    df: pd.DataFrame,
    target_col: str,
    control_cols: tuple[str, ...],
    *,
    slice_cols: tuple[str, ...] = ("date", "band"),
    rank_cols: tuple[str, ...] = ("date", "band", "industry"),
) -> pd.Series:
    """Orthogonalize `target_col` against `control_cols` and re-rank within `(date, band, industry)`."""
    resid = cross_sectional_orthogonalize(df, target_col, control_cols, slice_cols=slice_cols)
    return group_pct_rank(df, resid, group_cols=rank_cols)


def compute_price_and_gap_features(
    adj_prices: pd.DataFrame,
    amounts: pd.DataFrame,
    opens: pd.DataFrame,
    pre_closes: pd.DataFrame,
    signals: pd.DatetimeIndex,
) -> pd.DataFrame:
    """Compute causal 60d total vol, 20d median ADV, 20d Amihud impact, and 20d max overnight gap."""
    ret = adj_prices.pct_change(fill_method=None)
    impact = ret.abs() / amounts.where(amounts > 0)
    with np.errstate(divide="ignore", invalid="ignore"):
        abs_gap = (opens / pre_closes.where(pre_closes > 0) - 1.0).abs()

    vol = ret.rolling(60, min_periods=55).std().loc[signals]
    adv = amounts.rolling(20, min_periods=18).median().loc[signals]
    amihud = impact.rolling(20, min_periods=18).mean().loc[signals]
    max_gap = abs_gap.rolling(20, min_periods=15).max().loc[signals]

    res = pd.concat(
        {
            k: v.stack(future_stack=True)
            for k, v in [("vol", vol), ("adv", adv), ("impact", amihud), ("max_gap_20d", max_gap)]
        },
        axis=1,
    )
    res.index = res.index.set_names(["date", "code"])
    return res


def compute_ivol_vectorized(
    warmup_adj: pd.DataFrame,
    market_close: pd.Series,
    sample: pd.DataFrame,
) -> pd.DataFrame:
    """Exact batched 3x3 normal-equation leave-one-out 60d idiosyncratic volatility."""
    daily_ret = warmup_adj.pct_change(fill_method=None)
    mkt_ret = market_close.pct_change(fill_method=None).reindex(daily_ret.index)
    all_dates = daily_ret.index

    out_dates: list[pd.Timestamp] = []
    out_codes: list[str] = []
    out_ivols: list[float] = []

    for sig_date, grp in sample.groupby("date"):
        pos = all_dates.get_loc(sig_date)
        if not isinstance(pos, (int, np.integer)) or pos < 60:
            raise ValueError(f"insufficient warm-up history before {sig_date}")

        win_dates = all_dates[pos - 59 : pos + 1]
        codes = grp["code"].tolist()
        valid_codes = [c for c in codes if c in daily_ret.columns]
        if not valid_codes:
            continue

        sub = daily_ret.loc[win_dates, valid_codes].to_numpy(dtype=float)
        mkt = mkt_ret.loc[win_dates].to_numpy(dtype=float)
        ind_arr = grp.set_index("code").loc[valid_codes, "industry"].to_numpy()
        n_stocks = len(valid_codes)

        ind_ret_mat = np.full_like(sub, np.nan)
        has_peer = np.zeros(n_stocks, dtype=bool)
        for ind in np.unique(ind_arr):
            idx = np.flatnonzero(ind_arr == ind)
            if len(idx) < 2:
                continue
            blk = sub[:, idx]
            cnt_tot = np.sum(np.isfinite(blk), axis=1, keepdims=True)
            sum_tot = np.nansum(blk, axis=1, keepdims=True)
            loo_cnt = cnt_tot - np.isfinite(blk).astype(int)
            loo_sum = sum_tot - np.where(np.isfinite(blk), blk, 0.0)
            with np.errstate(invalid="ignore", divide="ignore"):
                ind_ret_mat[:, idx] = np.where(loo_cnt >= 1, loo_sum / np.maximum(loo_cnt, 1), np.nan)
            has_peer[idx] = np.any(loo_cnt >= 1, axis=0)

        ivols = np.full(n_stocks, np.nan, dtype=float)
        fin_mkt = np.isfinite(mkt)[:, None]

        peer_idx = np.flatnonzero(has_peer)
        if len(peer_idx):
            Y = sub[:, peer_idx]
            X2 = ind_ret_mat[:, peer_idx]
            X1 = np.broadcast_to(mkt[:, None], Y.shape)
            mask = np.isfinite(Y) & fin_mkt & np.isfinite(X2)
            n_obs = mask.sum(axis=0)
            ok = n_obs >= 50
            if np.any(ok):
                idx_ok = peer_idx[ok]
                m = mask[:, ok].astype(float)
                y = np.where(mask[:, ok], Y[:, ok], 0.0)
                x1 = np.where(mask[:, ok], X1[:, ok], 0.0)
                x2 = np.where(mask[:, ok], X2[:, ok], 0.0)
                n_v = n_obs[ok].astype(float)

                s1, s2 = x1.sum(axis=0), x2.sum(axis=0)
                s11, s12, s22 = (x1 * x1).sum(axis=0), (x1 * x2).sum(axis=0), (x2 * x2).sum(axis=0)
                sy, s1y, s2y = y.sum(axis=0), (x1 * y).sum(axis=0), (x2 * y).sum(axis=0)

                k_len = len(idx_ok)
                A = np.empty((k_len, 3, 3), dtype=float)
                A[:, 0, 0] = n_v
                A[:, 0, 1] = A[:, 1, 0] = s1
                A[:, 0, 2] = A[:, 2, 0] = s2
                A[:, 1, 1] = s11
                A[:, 1, 2] = A[:, 2, 1] = s12
                A[:, 2, 2] = s22
                b = np.stack([sy, s1y, s2y], axis=1)

                det = np.linalg.det(A)
                good_det = np.abs(det) > 1e-18
                coef = np.zeros((k_len, 3), dtype=float)
                if np.any(good_det):
                    coef[good_det] = np.linalg.solve(A[good_det], b[good_det][..., None])[..., 0]
                for j_bad in np.flatnonzero(~good_det):
                    design = np.column_stack([m[:, j_bad], x1[:, j_bad], x2[:, j_bad]])
                    coef[j_bad], _, _, _ = np.linalg.lstsq(design, y[:, j_bad], rcond=None)

                resid = (y - coef[:, 0] - coef[:, 1] * x1 - coef[:, 2] * x2) * m
                rss = (resid * resid).sum(axis=0)
                ivols[idx_ok] = np.sqrt(rss / np.maximum(n_v - 3.0, 1.0))

        solo_idx = np.flatnonzero(~has_peer)
        if len(solo_idx):
            Y = sub[:, solo_idx]
            X1 = np.broadcast_to(mkt[:, None], Y.shape)
            mask = np.isfinite(Y) & fin_mkt
            n_obs = mask.sum(axis=0)
            ok = n_obs >= 50
            if np.any(ok):
                idx_ok = solo_idx[ok]
                m = mask[:, ok].astype(float)
                y = np.where(mask[:, ok], Y[:, ok], 0.0)
                x1 = np.where(mask[:, ok], X1[:, ok], 0.0)
                n_v = n_obs[ok].astype(float)
                xm = x1.sum(axis=0) / n_v
                ym = y.sum(axis=0) / n_v
                dx, dy = (x1 - xm) * m, (y - ym) * m
                var_x = (dx * dx).sum(axis=0)
                beta = np.where(var_x > 1e-18, (dx * dy).sum(axis=0) / np.maximum(var_x, 1e-18), 0.0)
                alpha = ym - beta * xm
                resid = (y - alpha - beta * x1) * m
                rss = (resid * resid).sum(axis=0)
                ivols[idx_ok] = np.sqrt(rss / np.maximum(n_v - 2.0, 1.0))

        out_dates.extend([sig_date] * n_stocks)
        out_codes.extend(valid_codes)
        out_ivols.extend(ivols.tolist())

    return pd.DataFrame({"date": out_dates, "code": out_codes, "ivol": out_ivols})


def compute_roe_stability(sample_keys: pd.DataFrame, trailing_q: pd.DataFrame) -> pd.Series:
    """Strictly causal negative std of latest 4..8 distinct period_end TTM ROEs (`available_date < date`)."""
    q = trailing_q[["code", "available_date", "period_end", "q_roe"]].dropna().sort_values(
        ["code", "available_date", "period_end"]
    )
    grouped_q = {code: grp for code, grp in q.groupby("code", sort=False)}
    out = pd.Series(np.nan, index=sample_keys.index, dtype=float)
    for code, idx_grp in sample_keys.groupby("code", sort=False):
        qg = grouped_q.get(code)
        if qg is None or len(qg) < 4:
            continue
        avail = qg["available_date"].to_numpy()
        rdate = qg["period_end"].to_numpy()
        roes = qg["q_roe"].to_numpy(dtype=float)
        for row_idx, sig_dt in zip(idx_grp.index, idx_grp["date"].to_numpy()):
            pos = int(np.searchsorted(avail, sig_dt, side="left"))
            if pos < 4:
                continue
            seen: dict[object, float] = {}
            for k in range(pos):
                seen[rdate[k]] = roes[k]
            if len(seen) < 4:
                continue
            latest_vals = [seen[rd] for rd in sorted(seen.keys())[-8:]]
            out.at[row_idx] = -float(np.std(latest_vals, ddof=1))
    return out


def compute_micro_ohlcv_features(
    ohlcv_complete: dict[str, pd.DataFrame],
    ohlca_matrices: dict[str, pd.DataFrame],
    sample: pd.DataFrame,
) -> pd.DataFrame:
    """Compute causal 20d Parkinson vol, and 20d Upper Shadow."""
    op_c, hi_c, lo_c, cl_c = (
        ohlcv_complete["open"],
        ohlcv_complete["high"],
        ohlcv_complete["low"],
        ohlcv_complete["close"],
    )
    cl_m = ohlca_matrices["close"]
    park_scale = 4.0 * log(2.0)
    dates_m = cl_m.index
    sig_dates = pd.DatetimeIndex(sample["date"].unique()).sort_values()

    d_list, c_list, pk_list, us_list = [], [], [], []
    for sig_date in sig_dates:
        codes = sample.loc[sample["date"] == sig_date, "code"].unique().tolist()
        if not codes:
            continue
        pos = dates_m.get_loc(sig_date)
        if not isinstance(pos, (int, np.integer)) or pos < 20:
            raise ValueError(f"insufficient 20d history before {sig_date}")
        win20 = dates_m[pos - 19 : pos + 1]

        oh_idx = op_c.index[op_c.index <= sig_date][-20:]
        op20 = op_c.reindex(index=oh_idx, columns=codes).to_numpy(dtype=float)
        hi20 = hi_c.reindex(index=oh_idx, columns=codes).to_numpy(dtype=float)
        lo20 = lo_c.reindex(index=oh_idx, columns=codes).to_numpy(dtype=float)
        cl20 = cl_c.reindex(index=oh_idx, columns=codes).to_numpy(dtype=float)

        with warnings.catch_warnings(), np.errstate(divide="ignore", invalid="ignore"):
            warnings.simplefilter("ignore", RuntimeWarning)
            us_raw = np.maximum(hi20 - np.maximum(op20, cl20), 0.0) / np.where(cl20 > 0, cl20, np.nan)
            us_cnt = np.sum(np.isfinite(us_raw), axis=0)
            f_us = np.where(us_cnt >= 15, -np.nanmean(us_raw, axis=0), np.nan)

            hl_log2 = np.log(hi20 / np.where(lo20 > 0, lo20, np.nan)) ** 2
            pk_cnt = np.sum(np.isfinite(hl_log2), axis=0)
            f_pk = np.where(pk_cnt >= 15, -np.sqrt(np.nanmean(hl_log2, axis=0) / park_scale), np.nan)

        d_list.extend([sig_date] * len(codes))
        c_list.extend(codes)
        pk_list.extend(f_pk.tolist())
        us_list.extend(f_us.tolist())

    return pd.DataFrame(
        {
            "date": d_list,
            "code": c_list,
            "raw_parkinson": pk_list,
            "raw_upper_shadow": us_list,
        }
    )


def attach_orthogonal_scores(sample: pd.DataFrame) -> pd.DataFrame:
    """Compute within-(date, band, industry) ranks, OLS orthogonalized shadow, low-vol blend, and composites."""
    out = sample.copy()
    gcols = ("date", "band", "industry")

    out["f_ivol"] = group_pct_rank(out, -out["ivol_clean"], gcols)
    q_prof = out["q_profit"] / out["q_book"]
    q_accr = (out["q_cash"] - out["q_profit"]) / out["q_book"]
    r_prof = group_pct_rank(out, q_prof, gcols)
    r_accr = group_pct_rank(out, q_accr, gcols)
    is_fin = out["industry"].isin(FINANCIAL_INDUSTRIES)
    out["f_quality_clean"] = r_prof.where(is_fin, 0.5 * (r_prof + r_accr))

    out["f_value_ep"] = group_pct_rank(out, out["q_profit"] / out["mv"], gcols)
    out["f_value_bp"] = group_pct_rank(out, out["q_book"] / out["mv"].where(out["mv"] > 0), gcols)
    out["f_roe_stability"] = group_pct_rank(out, out["raw_roe_stability"], gcols)
    out["f_parkinson"] = group_pct_rank(out, out["raw_parkinson"], gcols)
    out["f_upper_shadow_raw"] = group_pct_rank(out, out["raw_upper_shadow"], gcols)
    # Strict cross-sectional OLS decollinearization of upper shadow against (f_ivol, f_parkinson)
    out["f_upper_shadow_ortho"] = orthogonalize_and_rank(
        out, "f_upper_shadow_raw", ("f_ivol", "f_parkinson"), slice_cols=("date", "band"), rank_cols=gcols
    )
    # Dual-core low-volatility blend (reduces VIF from 4.84 to ~1.15)
    raw_blend = 0.5 * out["f_ivol"].fillna(0.5) + 0.5 * out["f_parkinson"].fillna(0.5)
    out["f_lowvol_blend"] = group_pct_rank(out, raw_blend, gcols)

    # Dual-anchor valuation blend (E/P + B/P) eliminating the E/P = ROE * B/P 3-way VIF triangle
    raw_val_blend = 0.5 * out["f_value_ep"].fillna(0.5) + 0.5 * out["f_value_bp"].fillna(0.5)
    out["f_value_blend"] = group_pct_rank(out, raw_val_blend, gcols)

    f_iv = out["f_ivol"].fillna(0.5)
    f_bl = out["f_lowvol_blend"].fillna(0.5)
    f_sh = out["f_upper_shadow_ortho"].fillna(0.5)
    f_ql = out["f_quality_clean"].fillna(0.5)
    f_ep = out["f_value_ep"].fillna(0.5)
    f_vb = out["f_value_blend"].fillna(0.5)
    f_rs = out["f_roe_stability"].fillna(0.5)
    out["ts2_small_def3"] = 0.45 * f_iv + 0.25 * f_ql + 0.30 * f_ep
    out["ts2_ortho_mid"] = 0.35 * f_bl + 0.10 * f_sh + 0.20 * f_ql + 0.20 * f_ep + 0.15 * f_rs
    out["ts2_ortho_large"] = 0.30 * f_bl + 0.10 * f_sh + 0.15 * f_ql + 0.30 * f_vb + 0.15 * f_rs
    return out


def score_months(
    ds,
    signal_dates: pd.DatetimeIndex,
    *,
    bands: tuple[str, ...] = ALL_BANDS,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Build strictly causal TS2 A-share eligible table and orthogonalized factor sample on any cadence."""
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
    ohlcv_complete = load_complete_ohlcv(ds.paths, sample["code"].unique().tolist())
    micro_df = compute_micro_ohlcv_features(ohlcv_complete, ohlca, sample)
    sample = sample.merge(micro_df, on=["date", "code"], how="left", validate="1:1")

    scored = attach_orthogonal_scores(sample)
    return table, scored
