"""RC1 研究契约。这里只计算数值条件，不授权读取或消费独立样本。"""
import math
from statistics import mean, stdev

import numpy as np
import pandas as pd

from .policy import require

VERSION = "A01-RC1"
BANDS = ("20-50", "50-100", "100-200", "200-500")
CAPITAL = 20_000_000
MONTHS = 24
DAYS = 242
MAX_LOSS = .20
SHARPE = {"base": .80, "double": .50}
COSTS = {"base": 1., "double": 2.}


def contract():
    return dict(
        version=VERSION, market="CN-SH-SZ", currency="CNY", capital=CAPITAL,
        strategy="A01", long_only=True, leverage=False, derivatives=False, borrowing=False,
        target_by_band={band: .25 for band in BANDS}, stock_weight_cap_at_target=.0125,
        cash="uninvested_balance", cash_rate=0, benchmark="cash_only", turnover="actual_fills",
        signal="month_end_close", execution="next_open_sells_then_buys", drift="shares",
        max_prior_amount_fraction=.01, withholding="FIFO_cash_on_sale",
        commission_rate=.0003, minimum_commission=5, impact_rate=.0005,
        transfer_rate=.00001, sell_stamp_rate=.0005, commission_impact_multiple=dict(COSTS),
        sample_months=MONTHS, annual_days=DAYS, min_sharpe=dict(SHARPE), max_drawdown_loss=MAX_LOSS,
        net_must_beat_cash=True, attempts=1, tuning_trials=0, paired_scenarios=True,
        prior_state="cash", holdout_allowed=False, deployable=False,
    )


def measure(returns):
    values = [float(value) for value in returns]
    require(len(values) >= 2 and all(math.isfinite(x) and x > -1 for x in values), "invalid return")
    peak = wealth = 1.
    loss = 0.
    for r in values:
        wealth *= 1 + r
        require(math.isfinite(wealth) and wealth > 0, "invalid equity")
        peak = max(peak, wealth)
        loss = max(loss, 1 - wealth / peak)
    sigma = stdev(values)
    return dict(net=wealth - 1, annual=wealth ** (DAYS / len(values)) - 1,
                sharpe=mean(values) / sigma * math.sqrt(DAYS) if sigma > 0 else None,
                drawdown=-loss)


def failures(results):
    require(set(results) == set(SHARPE), "both cost scenarios required")
    failed = []
    for name, threshold in SHARPE.items():
        item = results[name]
        require(-1 < item["drawdown"] <= 0 and math.isfinite(item["net"]), "invalid metrics")
        if item["net"] <= 0:
            failed.append(name + ".cash")
        if item["sharpe"] is None or not math.isfinite(item["sharpe"]) or item["sharpe"] < threshold:
            failed.append(name + ".sharpe")
        if item["drawdown"] < -MAX_LOSS:
            failed.append(name + ".drawdown")
    return failed


def gate(paths, calendar, *, start_month, reconciled):
    """纯裁决函数。calendar 须由独立保管方按完整交易月提供，不从待测净值推断。"""
    require(reconciled is True, "independent reconciliation required")
    require(isinstance(calendar, pd.DatetimeIndex) and calendar.is_unique and calendar.is_monotonic_increasing
            and calendar.tz is None and calendar.equals(calendar.normalize()) and not calendar.hasnans,
            "invalid session calendar")
    months = pd.period_range(start_month, periods=MONTHS, freq="M")
    require(calendar.to_period("M").unique().equals(months), "expected 24 consecutive months")
    require(set(paths) == set(COSTS), "missing paired path")
    results = {}
    for name, returns in paths.items():
        require(isinstance(returns, pd.Series) and returns.index.equals(calendar)
                and returns.dtype.kind in "fiu" and np.isfinite(returns).all(), "incomplete ledger")
        results[name] = measure(returns)
    reasons = failures(results)
    return dict(numeric_conditions_met=not reasons, failures=reasons, results=results,
                deployable=False, holdout_allowed=False)
