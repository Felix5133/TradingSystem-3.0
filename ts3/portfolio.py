"""Portfolio construction: exact industry seats, score_invvol tilt, hysteresis, and entry_gap filter."""
from __future__ import annotations

import numpy as np
import pandas as pd

DEFAULT_TARGET_NAMES = 30
MAX_SINGLE_STOCK_WEIGHT = 0.05


def allocate_industry_seats(
    counts: pd.Series,
    target_n: int = DEFAULT_TARGET_NAMES,
    max_weight: float = MAX_SINGLE_STOCK_WEIGHT,
) -> pd.Series:
    """Allocate seats per industry proportional to pool counts while guaranteeing <= max_weight."""
    total = int(counts.sum())
    if total < target_n or int(counts.min()) < 1:
        raise ValueError("insufficient stocks for industry seat allocation")
    min_seats_per_unit = int(round(1.0 / max_weight))
    desired = counts * target_n / total
    n = ((counts * min_seats_per_unit + total - 1) // total).astype(int)
    n = n.clip(lower=1, upper=counts)
    while int(n.sum()) < target_n:
        shortfall = (desired - n).where(n < counts)
        if shortfall.isna().all():
            break
        n.loc[shortfall.idxmax()] += 1
    return n


def _capped_normalize(raw: np.ndarray, budget: float, cap: float) -> np.ndarray:
    k = len(raw)
    if k == 0:
        return np.array([], dtype=float)
    if budget > k * cap + 1e-9:
        raise ValueError(f"infeasible cap: budget={budget:.6f} > {k} * {cap:.6f}")
    weights = np.zeros(k, dtype=float)
    free = np.ones(k, dtype=bool)
    scores = np.where(np.isfinite(raw) & (raw > 0), raw, 1.0)
    while free.any():
        rem = budget - weights[~free].sum()
        if rem <= 1e-12:
            break
        weights[free] = scores[free] / scores[free].sum() * rem
        over = free & (weights > cap + 1e-12)
        if not over.any():
            break
        weights[over] = cap
        free[over] = False
    return weights


def compute_entry_gap_flags(
    sample: pd.DataFrame,
    *,
    gap_col: str = "max_gap_20d",
    exclude_fraction: float = 0.20,
    target_n: int = DEFAULT_TARGET_NAMES,
    max_weight: float = MAX_SINGLE_STOCK_WEIGHT,
) -> pd.Series:
    """Flag top `exclude_fraction` highest overnight-gap stocks within each `(date, band, industry)`.

    Follows Round 20 quota safety rule: never excludes more names than `(industry_count - industry_seats)`
    so every industry seat quota always remains feasible.
    """
    flags = pd.Series(False, index=sample.index)
    if exclude_fraction <= 0 or gap_col not in sample.columns:
        return flags

    for _, g in sample.groupby(["date", "band"], observed=True):
        if len(g) < target_n:
            continue
        quota = allocate_industry_seats(g.groupby("industry").size(), target_n=target_n, max_weight=max_weight)
        ordered = g.sort_values("code")
        grp_ind = ordered[gap_col].fillna(-1.0).groupby(ordered["industry"])
        ranks = grp_ind.rank(method="first", ascending=False)
        ind_sizes = ordered.groupby("industry")["code"].transform("size")
        room = ind_sizes - ordered["industry"].map(quota)
        limit = np.floor(ind_sizes * exclude_fraction).astype(int).clip(lower=0, upper=room)
        flags.loc[ordered.index] = (ranks <= limit).to_numpy(dtype=bool)
    return flags


def build_targets(
    sample: pd.DataFrame,
    score_col: str,
    dates: pd.DatetimeIndex,
    *,
    industry_neutral: bool = True,
    target_n: int = DEFAULT_TARGET_NAMES,
    buffer_mult: int = 3,
    holding_bonus: float = 0.06,
    initial_held: set[str] | None = None,
    realized_held_by_date: dict[pd.Timestamp, set[str]] | None = None,
    entry_gap_exclude_fraction: float = 0.20,
    gap_col: str = "max_gap_20d",
    weighting: str = "score_invvol",
    max_weight: float = MAX_SINGLE_STOCK_WEIGHT,
    vol_col: str = "ivol_clean",
) -> dict[pd.Timestamp, dict[str, float]]:
    """Construct target weights with industry neutrality, turnover hysteresis, and new-entry gap filter.

    When `entry_gap_exclude_fraction > 0`, stocks flagged for high 20-day overnight gap are excluded
    ONLY if they are NOT currently held (`code not in active_held`), eliminating unnecessary turnover
    on existing positions while protecting new entries against extreme gap risk.
    """
    if weighting not in ("equal", "score_invvol"):
        raise ValueError(f"unsupported weighting mode: {weighting}")
    if buffer_mult < 1 or holding_bonus < 0 or not (0.0 <= entry_gap_exclude_fraction < 1.0):
        raise ValueError("invalid buffer, holding_bonus, or entry_gap_exclude_fraction")

    sample_dates = pd.DatetimeIndex(sample["date"].unique()).as_unit("ns").sort_values()
    if not sample_dates.equals(dates.as_unit("ns")):
        raise ValueError("sample dates do not match requested signal dates")

    work = sample.copy()
    work["_gap_flag"] = compute_entry_gap_flags(
        work,
        gap_col=gap_col,
        exclude_fraction=entry_gap_exclude_fraction,
        target_n=target_n,
        max_weight=max_weight,
    )
    ordered = work.sort_values(["date", score_col, "code"], ascending=[True, False, True])

    previous: set[str] = set(initial_held) if initial_held else set()
    history: dict[pd.Timestamp, dict[str, float]] = {}

    for date, group in ordered.groupby("date"):
        if len(group) < target_n:
            raise ValueError(f"insufficient names ({len(group)}) at {date}")

        active_held = (
            realized_held_by_date.get(date, set())
            if realized_held_by_date is not None
            else previous
        )

        if holding_bonus > 0.0 and previous:
            group = group.copy()
            group["_eff_score"] = group[score_col] + np.where(group["code"].isin(previous), holding_bonus, 0.0)
            group = group.sort_values(["_eff_score", "code"], ascending=[False, True])

        selected: dict[str, float] = {}
        vol_vals = group[vol_col].dropna() if vol_col in group.columns else pd.Series(dtype=float)
        v_lo = max(float(vol_vals.quantile(0.10)) if len(vol_vals) >= 5 else 0.005, 1e-4)
        v_hi = max(float(vol_vals.quantile(0.90)) if len(vol_vals) >= 5 else 0.10, v_lo)

        if industry_neutral:
            counts = group.groupby("industry").size()
            alloc = allocate_industry_seats(counts, target_n=target_n, max_weight=max_weight)
            blocks = [
                (blk, int(alloc.loc[ind]), len(blk) / len(group))
                for ind, blk in group.groupby("industry")
            ]
        else:
            blocks = [(group, target_n, 1.0)]

        for blk, n_seats, sector_budget in blocks:
            # Position-aware entry gap filter: exempt currently held stocks!
            if entry_gap_exclude_fraction > 0.0:
                blocked_mask = blk["_gap_flag"].to_numpy(dtype=bool) & ~blk["code"].isin(active_held).to_numpy(dtype=bool)
                eligible_blk = blk.loc[~blocked_mask]
                if len(eligible_blk) < n_seats:
                    eligible_blk = blk
            else:
                eligible_blk = blk

            codes = eligible_blk["code"].tolist()
            keep = [c for c in codes[: n_seats * buffer_mult] if c in previous]
            picks = (keep + [c for c in codes if c not in keep])[:n_seats]

            if weighting == "equal" or len(picks) == 1:
                w = np.full(len(picks), sector_budget / len(picks), dtype=float)
            else:
                sub = blk.set_index("code").loc[picks]
                sc = sub[score_col].to_numpy(dtype=float)
                sc_pos = np.clip(np.where(np.isfinite(sc), sc, 0.5), 0.0, 1.0) + 0.5
                vv = sub[vol_col].to_numpy(dtype=float)
                vv_clip = np.clip(np.where(np.isfinite(vv) & (vv > 0), vv, v_hi), v_lo, v_hi)
                w = _capped_normalize(sc_pos / vv_clip, sector_budget, max_weight)

            for code, weight in zip(picks, w):
                selected[code] = float(weight)

        previous = set(selected)
        if max(selected.values()) > max_weight + 1e-8 or not np.isclose(sum(selected.values()), 1.0):
            raise ValueError(f"invalid target weights at {date}")
        history[date] = selected

    return history
