import unittest

import numpy as np
import pandas as pd

from ts3.execution import calculate_fees, replay, round_lot
from ts3.factors import compute_price_and_gap_features
from ts3.market import asof_attach, bucket_market_cap
from ts3.p2 import composite
from ts3.p2_audit import compare_reference
from ts3.portfolio import build_targets
from ts3.reconcile import reconcile
from ts3.tax import after_tax, dividend_tax_rate_for_holding_days

CODE = "000001"


def fixture(n=6):
    dates = pd.bdate_range("2024-01-02", periods=n)
    idx = pd.MultiIndex.from_product([dates, [CODE]], names=["date", "code"])
    panel = pd.DataFrame(dict(open=10., close=10., pre_close=10., amount=1.e7, tradable=True,
                              factor=1., delisted=False, st=False), index=idx)
    dividends = pd.DataFrame({"ex_date": [dates[3]], "code": [CODE], "div_per_share": [.5]})
    return dates, panel, dividends


def example():
    days, panel, divs = fixture()
    plan = {days[0]: {CODE: .5}, days[2]: {}}
    account, orders, holdings = replay(panel, plan, capital=10000)
    post, _ = after_tax(panel, account, orders, divs)
    return panel, orders, holdings, account.join(post.add_prefix("post_")), divs, 10000


class SelectionTest(unittest.TestCase):
    def test_market_cap_boundaries(self):
        bands = bucket_market_cap(pd.Series([19, 20, 50, 100, 200, 500]) * 1e8)
        self.assertTrue(bands.isna().iloc[[0, 5]].all())
        self.assertEqual(bands.iloc[1:5].tolist(), ["20-50", "50-100", "100-200", "200-500"])

    def test_same_day_and_late_older_revision_excluded(self):
        frame = pd.DataFrame(dict(code=[CODE] * 3, date=pd.to_datetime(["2024-04-01", "2024-04-02", "2024-05-02"])))
        reports = pd.DataFrame(dict(code=[CODE] * 2, available_date=pd.to_datetime(["2024-04-01", "2024-05-01"]),
                                    period=pd.to_datetime(["2023-12-31", "2023-09-30"]), value=[10, 20]))
        joined = asof_attach(frame, reports, "period", ["value"])
        self.assertTrue(pd.isna(joined.value.iloc[0]))
        self.assertEqual(joined.value.iloc[1:].tolist(), [10, 10])

    def test_future_quotes_cannot_change_prior_signal(self):
        dates = pd.bdate_range("2021-01-01", periods=80)
        close = pd.DataFrame({CODE: np.arange(80) + 100.}, index=dates)
        adv = close * 1e7
        before = compute_price_and_gap_features(close, adv, close, close, dates[65:66])
        close.iloc[66:] *= 100
        after = compute_price_and_gap_features(close, adv, close, close, dates[65:66])
        pd.testing.assert_frame_equal(before, after, check_exact=True)

    def test_full_investment_industry_and_cap(self):
        dates = pd.DatetimeIndex(["2020-01-31"])
        data = pd.DataFrame(dict(code=[f"{i:06d}" for i in range(60)], date=dates[0], band="50-100", industry=["a"]*20+["b"]*40,
                                 score=np.linspace(0., 1., 60), max_gap_20d=np.arange(60), ivol_clean=.02))
        weights = build_targets(data, "score", dates)[dates[0]]
        self.assertAlmostEqual(sum(weights.values()), 1.)
        self.assertAlmostEqual(sum(w for c, w in weights.items() if int(c) < 20), 1/3)
        self.assertLessEqual(max(weights.values()), .05000001)
        self.assertEqual(len(weights), 30)


class TradingTest(unittest.TestCase):
    def test_open_sell_on_ex_date_and_tax(self):
        args = example()
        _, orders, holdings, ledger, _, _ = args
        self.assertEqual(orders.quantity.tolist(), [500, 500])
        self.assertTrue((orders.date > orders.signal_date).all())
        self.assertEqual(holdings.shares.tolist(), [500, 500])
        self.assertEqual(orders.commission.tolist(), [5., 5.])
        self.assertAlmostEqual(ledger.cash.iloc[-1], 10000 - 15.1 - 2.5)
        self.assertAlmostEqual(ledger.post_tax.sum(), 50.)
        self.assertAlmostEqual(ledger.post_equity.iloc[-1], ledger.cash.iloc[-1] - 50.)
        reconcile(*args)

    def test_halt_and_bidirectional_limit_retry(self):
        days, frame, _ = fixture(7)
        frame.loc[(days[1], CODE), "tradable"] = False
        frame.loc[(days[2], CODE), "open"] = 11
        frame.loc[(days[4], CODE), "open"] = 9
        _, orders, _ = replay(frame, {days[0]: {CODE: .5}, days[3]: {}}, capital=10000)
        self.assertEqual(orders.status.tolist(), ["halt", "limit_up", "filled", "limit_down", "filled"])
        self.assertEqual(orders.quantity.tolist(), [0, 0, 500, 0, 500])

    def test_fifo_partial_sale_two_tax_brackets(self):
        days, frame, divs = fixture(40)
        divs["ex_date"] = days[31]
        plan = {days[0]: {CODE: .2}, days[29]: {CODE: .51}, days[31]: {CODE: .11}}
        daily, orders, book = replay(frame, plan, capital=10000)
        self.assertEqual(orders.quantity.tolist(), [200, 300, 400])
        post, _ = after_tax(frame, daily, orders, divs)
        self.assertAlmostEqual(post.tax.sum(), 200 * .5 * .10 + 200 * .5 * .20)
        reconcile(frame, orders, book, daily.join(post.add_prefix("post_")), divs, 10000)

    def test_stale_writeoff_only_after_sixty_sessions(self):
        days, frame, _ = fixture(64)
        frame.loc[frame.index.get_level_values("date") >= days[2], "tradable"] = False
        daily, _, _ = replay(frame, {days[0]: {CODE: .5}}, capital=10000)
        self.assertEqual(daily.writeoff.iloc[61], 0.)
        self.assertEqual(daily.writeoff.iloc[62], 5000.)
        self.assertEqual(daily.positions.iloc[62], 0)

    def test_capacity_and_lot(self):
        days, frame, _ = fixture()
        frame["amount"] = 100000.
        daily, orders, _ = replay(frame, {days[0]: {CODE: .25}}, capital=10000)
        self.assertEqual(orders.quantity.tolist(), [100, 100])
        self.assertEqual(orders.remaining.tolist(), [100, 0])
        self.assertTrue((daily.cash >= 0).all())
        self.assertEqual([round_lot("688111", n) for n in (199, 201)], [0, 201])

    def test_factor_adjustment_and_writeoff(self):
        days, frame, divs = fixture()
        frame.loc[(days[2], CODE), ["factor", "close"]] = [1.333, 7.5]
        frame.loc[(days[3], CODE), ["delisted", "tradable"]] = [True, False]
        daily, orders, book = replay(frame, {days[0]: {CODE: .5}}, capital=10000)
        self.assertEqual(book.shares.tolist(), [500, 666])
        self.assertAlmostEqual(daily.cash.iloc[2] - daily.cash.iloc[1], .5 * 10 / 1.333)
        self.assertEqual(daily.writeoff.iloc[3], 666 * 7.5)
        post, _ = after_tax(frame, daily, orders, divs)
        reconcile(frame, orders, book, daily.join(post.add_prefix("post_")), divs, 10000)

    def test_charges_and_tax_thresholds(self):
        self.assertEqual([dividend_tax_rate_for_holding_days(n) for n in (30, 31, 365, 366)], [.2, .1, .1, 0])
        self.assertEqual(calculate_fees(10000, True, 20220428, 1), (5., .2, 10., 5.))
        self.assertEqual(calculate_fees(10000, True, 20230828, 1), (5., .1, 5., 5.))

    def test_tampering_is_detected(self):
        for slot, col in [(1, "commission"), (1, "price"), (2, "shares"), (3, "cash"), (3, "post_tax")]:
            args = example()
            args[slot].loc[args[slot].index[0], col] += 1
            with self.subTest(field=col), self.assertRaises((AssertionError, ValueError)):
                reconcile(*args)

    def test_daily_equal_weight_not_equal_initial_capital(self):
        basket = composite([pd.Series([0., .4, -.2])] + [pd.Series([0., 0., 0.])] * 3)
        self.assertAlmostEqual(basket.equity.iloc[-1], 20_000_000 * 1.1 * .95)
        changed = basket.copy()
        changed.loc[1, "equity"] += .01
        with self.assertRaises(ValueError):
            compare_reference(basket, changed)
