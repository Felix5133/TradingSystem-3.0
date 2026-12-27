import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

import numpy as np
import pandas as pd

from ts3.catalog import fingerprint
from ts3.ledger import append, connect, create
from ts3.p4 import PUBLIC, claim, validate
from ts3.policy import HISTORY
from ts3.rc1 import contract, failures, gate, measure


class NumericGate(unittest.TestCase):
    def setUp(self):
        self.dates = pd.bdate_range("2050-01-01", "2051-12-31")
        values = np.resize([.002, -.001], len(self.dates))
        self.paths = {name: pd.Series(values.copy(), index=self.dates) for name in ("base", "double")}

    def evaluate(self, **kwargs):
        return gate(self.paths, self.dates, start_month="2050-01", **kwargs)

    def test_limits_and_budget(self):
        rules = contract()
        self.assertEqual(rules["attempts"], 1)
        self.assertEqual(rules["tuning_trials"], 0)
        self.assertEqual(rules["sample_months"], 24)
        self.assertEqual(list(rules["target_by_band"].values()), [.25]*4)
        self.assertFalse(rules["leverage"] or rules["derivatives"])
        result = self.evaluate(reconciled=True)
        self.assertTrue(result["numeric_conditions_met"])
        self.assertFalse(result["deployable"] or result["holdout_allowed"])

    def test_thresholds_inclusive_but_cash_strict(self):
        cases = {"base": dict(drawdown=-.2, net=.01, sharpe=.8),
                 "double": dict(drawdown=-.2, net=.01, sharpe=.5)}
        self.assertEqual(failures(cases), [])
        cases["base"]["net"] = 0
        cases["double"].update(drawdown=-.200001, sharpe=.499999)
        self.assertCountEqual(failures(cases), ["base.cash", "double.sharpe", "double.drawdown"])

    def test_first_day_drawdown_and_zero_variance(self):
        self.assertAlmostEqual(measure([-.25, .5])["drawdown"], -.25)
        self.paths["double"][:] = .01
        self.assertIn("double.sharpe", self.evaluate(reconciled=True)["failures"])

    def test_no_unverified_or_partial_result(self):
        with self.assertRaises(ValueError):
            self.evaluate(reconciled=False)
        self.paths["double"] = self.paths["double"].iloc[1:]
        with self.assertRaises(ValueError):
            self.evaluate(reconciled=True)
        del self.paths["double"]
        with self.assertRaises(ValueError):
            self.evaluate(reconciled=True)

    def test_calendar_and_bad_returns(self):
        for bad in (self.dates[25:], self.dates[::-1], self.dates.insert(0, self.dates[0])):
            with self.assertRaises(ValueError):
                gate(self.paths, bad, start_month="2050-01", reconciled=True)
        for value in (np.nan, np.inf, -1.):
            self.paths["base"].iloc[0] = value
            with self.assertRaises(ValueError):
                self.evaluate(reconciled=True)


class LockTests(unittest.TestCase):
    def test_interruption_and_refreeze(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory).resolve() / "test.sqlite3"
            create(path, dict(snapshot={}, history=[(s, k, vars(w)) for s, k, w in HISTORY]))
            with connect(path, write=True) as (db, _):
                claim(db, "one", "lock")
            with self.assertRaisesRegex(ValueError, "unfinished"):
                with connect(path, write=True) as (db, _):
                    claim(db, "two", "lock")
            with connect(path, write=True) as (db, _):
                append(db, "p4_frozen", "one", {})
            with self.assertRaisesRegex(ValueError, "already frozen"):
                with connect(path, write=True) as (db, _):
                    claim(db, "three", "other")

    def test_public_snapshot_and_tamper(self):
        summary = json.loads(PUBLIC.read_bytes())
        validate(summary, public_only=True)
        self.assertEqual(summary["body"]["history_failures"], ["base.drawdown", "double.drawdown"])
        for key in ("rule", "source", "history", "p5"):
            changed = deepcopy(summary)
            body = changed["body"]
            if key == "rule":
                body["settings"]["contract"]["attempts"] = 2
            elif key == "source":
                body["settings"]["sha256"]["ts3/p4.py"] = "0"*64
            elif key == "history":
                body["history"]["base"]["net"] += .01
            else:
                body["p5"] = "PASS"
            changed["lock_sha256"] = fingerprint(body)
            with self.assertRaises(ValueError):
                validate(changed, public_only=True)
