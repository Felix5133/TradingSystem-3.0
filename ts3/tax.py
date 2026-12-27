"""按 485a55d2 的 FIFO 红利税口径从税前日收益扣税。"""
from collections import deque
from dataclasses import dataclass
import numpy as np
import pandas as pd


def dividend_tax_rate_for_holding_days(holding_days: int) -> float:
    """TS2 historical model assumptions.

    - Holding period <= 30 calendar days (1 month): 20%
    - 30 < Holding period <= 365 calendar days (1 month to 1 year): 10%
    - Holding period > 365 calendar days (> 1 year): 0% (exempt)
    """
    if holding_days <= 30:
        return 0.20
    if holding_days <= 365:
        return 0.10
    return 0.0


@dataclass
class _TaxLot:
    buy_date: pd.Timestamp
    shares: float
    factor: float
    # Accumulated gross cash dividends per current share collected while holding this lot
    dividends_per_share: list[tuple[pd.Timestamp, float]]


def after_tax(
    panel: pd.DataFrame,
    ledger: pd.DataFrame,
    orders: pd.DataFrame,
    dividends: pd.DataFrame,
) -> tuple[pd.DataFrame, dict[str, object]]:
    """Reconstruct lot-by-lot FIFO holdings, match ex-dividend payouts, and deduct differentiated dividend tax on sells.

    A lot bought on `buy_date` receives a cash dividend with ex-date `ex_date` if and only if
    `buy_date < ex_date` and the shares remain held across the close prior to `ex_date`
    (i.e. not sold before `ex_date`; selling at `ex_date` open still collects the ex-date dividend).
    """
    filled = orders.loc[orders["quantity"].gt(0)].copy()
    buys_by_day: dict[pd.Timestamp, list[tuple[str, int]]] = {}
    sells_by_day: dict[pd.Timestamp, list[tuple[str, int]]] = {}
    for row in filled.itertuples():
        dt = pd.Timestamp(row.date)
        if row.side == "buy":
            buys_by_day.setdefault(dt, []).append((str(row.code), int(row.quantity)))
        else:
            sells_by_day.setdefault(dt, []).append((str(row.code), int(row.quantity)))

    sessions = ledger.index
    start_dt, end_dt = sessions[0], sessions[-1]
    div_sub = dividends.loc[(dividends["ex_date"] >= start_dt) & (dividends["ex_date"] <= end_dt)]
    divs_by_day: dict[pd.Timestamp, list[tuple[str, float]]] = {}
    for row in div_sub.itertuples():
        divs_by_day.setdefault(pd.Timestamp(row.ex_date), []).append((str(row.code), float(row.div_per_share)))

    idx = panel.index
    factors = panel["factor"].to_numpy(dtype=float)
    code_to_id = {c: i for i, c in enumerate(idx.levels[1])}
    starts = np.searchsorted(idx.codes[0], idx.levels[0].get_indexer(sessions))
    lookup = np.empty(len(code_to_id), dtype=int)

    lots_book: dict[str, deque[_TaxLot]] = {}
    daily_tax_cny = np.zeros(len(sessions), dtype=float)

    total_gross_div = 0.0
    tax_20_cny = 0.0
    tax_10_cny = 0.0
    exempt_div_cny = 0.0
    taxable_div_events = 0

    for s_idx, (day, a, b) in enumerate(zip(sessions, starts, [*starts[1:], len(panel)])):
        lookup.fill(-1)
        lookup[idx.codes[1][a:b]] = np.arange(a, b)

        # 1) Adjust existing lots for split/bonus share ratio changes before open trades & credit ex-date dividends
        day_divs = dict(divs_by_day.get(day, ()))
        for code in sorted(lots_book.keys()):
            q_lots = lots_book.get(code)
            if not q_lots:
                continue
            cid = code_to_id.get(code, -1)
            row_i = lookup[cid] if cid >= 0 else -1
            if row_i >= 0:
                cur_fac = float(factors[row_i])
                if np.isfinite(cur_fac) and cur_fac > 0:
                    for lot in q_lots:
                        if cur_fac != lot.factor and lot.factor > 0:
                            ratio = cur_fac / lot.factor
                            lot.shares *= ratio
                            lot.dividends_per_share = [(ed, dps / ratio) for ed, dps in lot.dividends_per_share]
                            lot.factor = cur_fac

            if code in day_divs:
                dps_today = day_divs[code]
                for lot in q_lots:
                    if lot.buy_date < day and lot.shares > 0:
                        total_gross_div += lot.shares * dps_today
                        lot.dividends_per_share.append((day, dps_today))
                        taxable_div_events += 1

        # 2) Settle sells at `day` open using strict FIFO and withhold differentiated dividend tax
        for code, sell_qty in sells_by_day.get(day, ()):
            q_lots = lots_book.get(code)
            if not q_lots:
                continue
            rem = float(sell_qty)
            while rem > 1e-6 and q_lots:
                head = q_lots[0]
                take = min(rem, head.shares)
                hold_days = int((day - head.buy_date).days)
                rate = dividend_tax_rate_for_holding_days(hold_days)
                lot_gross_div = sum(dps for _, dps in head.dividends_per_share) * take
                if lot_gross_div > 0:
                    tax_amt = lot_gross_div * rate
                    daily_tax_cny[s_idx] += tax_amt
                    if rate >= 0.19:
                        tax_20_cny += tax_amt
                    elif rate >= 0.09:
                        tax_10_cny += tax_amt
                    else:
                        exempt_div_cny += lot_gross_div
                head.shares -= take
                rem -= take
                if head.shares <= 1e-6:
                    q_lots.popleft()
            if not q_lots:
                lots_book.pop(code, None)

        # 3) Record new buys at `day` open (eligible only for strictly future ex-dates `> day`)
        for code, buy_qty in buys_by_day.get(day, ()):
            cid = code_to_id.get(code, -1)
            row_i = lookup[cid] if cid >= 0 else -1
            cur_fac = float(factors[row_i]) if (row_i >= 0 and np.isfinite(factors[row_i]) and factors[row_i] > 0) else 1.0
            lots_book.setdefault(code, deque()).append(
                _TaxLot(buy_date=day, shares=float(buy_qty), factor=cur_fac, dividends_per_share=[])
            )

    # Compute unrealized accrued tax at terminal date for transparency
    accrued_end_tax = 0.0
    for code in sorted(lots_book.keys()):
        q_lots = lots_book[code]
        for lot in q_lots:
            if lot.shares > 1e-6 and lot.dividends_per_share:
                h_days = int((end_dt - lot.buy_date).days)
                rate = dividend_tax_rate_for_holding_days(h_days)
                accrued_end_tax += lot.shares * sum(dps for _, dps in lot.dividends_per_share) * rate

    # Reconstruct exact compounding after-tax ledger
    orig_eq = ledger["equity"].to_numpy(dtype=float)
    orig_ret = ledger["returns"].to_numpy(dtype=float)
    prev_eq = np.concatenate([[orig_eq[0]], orig_eq[:-1]])
    tax_drag_rate = np.where(prev_eq > 0, daily_tax_cny / prev_eq, 0.0)
    tax_drag_rate[0] = 0.0
    after_ret = orig_ret - tax_drag_rate
    after_ret[0] = 0.0
    after_eq = float(orig_eq[0]) * np.cumprod(1.0 + after_ret)
    after_peak = np.maximum.accumulate(after_eq)
    after_dd = after_eq / after_peak - 1.0
    scale_ratio = np.where(orig_eq > 0, after_eq / orig_eq, 1.0)
    after_cash = np.maximum(0.0, ledger["cash"].to_numpy(dtype=float) * scale_ratio)

    after_ledger = pd.DataFrame(
        {
            "equity": after_eq,
            "tax": daily_tax_cny,
            "returns": after_ret,
            "drawdown": after_dd,
            "cash": after_cash,
            "turnover": ledger["turnover"].to_numpy(dtype=float),
            "costs": ledger["costs"].to_numpy(dtype=float) + daily_tax_cny,
        },
        index=sessions,
    )

    realized_tax_total = float(daily_tax_cny.sum())
    report = dict(
        gross_dividends_cny=round(total_gross_div, 2),
        realized_tax_cny=round(realized_tax_total, 2),
        tax_20pct_bucket_cny=round(tax_20_cny, 2),
        tax_10pct_bucket_cny=round(tax_10_cny, 2),
        exempt_gt1yr_div_cny=round(exempt_div_cny, 2),
        terminal_accrued_tax_cny=round(accrued_end_tax, 2),
        effective_realized_tax_rate=(realized_tax_total / total_gross_div) if total_gross_div > 0 else 0.0,
        dividend_events_matched=taxable_div_events,
    )
    return after_ledger, report


class Withholding:
    """按原始买入批次记录除息权利，只有实际卖出才扣现金。"""

    def __init__(self, dividends):
        self.events = {}
        for row in dividends.itertuples():
            self.events.setdefault(row.ex_date, {})[row.code] = float(row.div_per_share)
        self.lots = {}

    def open(self, day, factor_at):
        for code, dividend in self.events.get(day, {}).items():
            for lot in self.lots.get(code, ()):
                factor = factor_at(code)
                if np.isfinite(factor) and factor > 0:
                    lot.shares *= factor / lot.factor
                    lot.factor = factor
                lot.dividends_per_share.append((lot.factor, dividend))

    def fill(self, code, day, quantity, factor):
        if quantity > 0:
            self.lots.setdefault(code, deque()).append(_TaxLot(day, quantity, factor, []))
            return 0.
        remaining, tax = -quantity, 0.
        lots = self.lots[code]
        while remaining > 1e-6:
            if not lots or lots[0].buy_date >= day:
                raise ValueError("invalid FIFO balance")
            lot = lots[0]
            lot.shares *= factor / lot.factor
            lot.factor = factor
            take = min(remaining, lot.shares)
            gross = sum(f * d for f, d in lot.dividends_per_share) * take / factor
            tax += gross * dividend_tax_rate_for_holding_days((day - lot.buy_date).days)
            remaining -= take
            lot.shares -= take
            if lot.shares <= 1e-6:
                lots.popleft()
        return tax
