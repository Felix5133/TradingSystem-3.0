import unittest

import numpy as np
import pandas as pd

from ts3.execution import replay
from ts3.p3 import combine
from ts3.p3_carry import reconstruct
from ts3.p3_risk import proxy
from ts3.reconcile import reconcile


class AccountTest(unittest.TestCase):
    def test_tax_before_buy_reduces_lot_and_mismatch_is_detected(self):
        dates = pd.bdate_range("2024-01-02", periods=5)
        a, b = "000001", "000002"
        index = pd.MultiIndex.from_product([dates, [a, b]], names=["date", "code"])
        panel = pd.DataFrame(dict(open=10., close=10., pre_close=10., amount=1e8, tradable=True,
                                  factor=1., delisted=False, st=False), index=index)
        div = pd.DataFrame(dict(code=[a], ex_date=[dates[3]], div_per_share=[1.]))
        plan = {dates[0]: {a: .99}, dates[2]: {b: 1.}}
        before = replay(panel, plan, capital=10100)[1]
        daily, trades, holdings = replay(panel, plan, capital=10100, cash_dividends=div)
        self.assertEqual(before.quantity.iloc[2], 1000)
        self.assertEqual(trades.quantity.iloc[2], 900)
        self.assertAlmostEqual(trades.tax.sum(), 180)
        reconcile(panel, trades, holdings, daily, div, 10100, cash_tax=True)
        trades.loc[1, "tax"] -= 1
        with self.assertRaises(AssertionError):
            reconcile(panel, trades, holdings, daily, div, 10100, cash_tax=True)

    def test_weights_conserved_and_delay_not_anticipatory(self):
        dates = pd.bdate_range("2020-01-01", periods=75)
        frame = pd.DataFrame([(day, band, str(i+20*j), .05) for day in dates[:72]
                              for j, band in enumerate(["20-50", "50-100", "100-200", "200-500"])
                              for i in range(20)], columns=["date", "band", "code", "weight"])
        targets = combine(frame, dates, delay=2)
        self.assertEqual(min(targets), dates[2])
        self.assertAlmostEqual(sum(targets[dates[2]].values()), 1)
        with self.assertRaisesRegex(AssertionError, "tolerance"):
            combine(frame.iloc[1:], dates)

    def test_funding_only_on_prior_inventory(self):
        prices = pd.DataFrame(dict(mark_open=[10., 10.], spot_open=10., spot_close=10., mark_close=10.,
                                   funding=.01, mark_high=10., open=10., close=10.))
        result = reconstruct(prices, pd.Series([2., 0.]))
        self.assertEqual(result.funding.tolist(), [0., .2])
        self.assertAlmostEqual(result.equity.iloc[-1], 10000 + .2 - 40*.00075*2)
        self.assertEqual(result.locked.iloc[-1], 20)

    def test_hedge_uses_integer_lots_and_past_data(self):
        dates = pd.bdate_range("2021-01-01", periods=110)
        px = pd.DataFrame({"IM": 6000.+np.arange(110), "IC": 5000.+np.arange(110)}, index=dates)
        r = px.pct_change().fillna(0)
        first = proxy(r, px)
        self.assertTrue((first.IM % 1 == 0).all())
        px.iloc[91:] *= 1.02
        pd.testing.assert_frame_equal(first.iloc[:91], proxy(r, px).iloc[:91])
