from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import date
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import pandas as pd

from ts3.catalog import fingerprint
from ts3.factors import score_months
from ts3.p5 import boundary
from ts3.p5_custody import (DEMO, calendar, database, execute, provision, screen, verify_receipt)
from ts3.p5_demo import fixture
from ts3.p5_engine import dataset, evaluate, score_delivery

TODAY = date(2052, 1, 1)


def stub(*_):
    return dict(mode=DEMO, deployable=False, holdout_allowed=False)


class CustodyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan, cls.manifest, cls.parts = fixture()

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name).resolve() / "demo.db"
        provision(self.path, self.plan, self.manifest)

    def events(self):
        with closing(database(self.path)) as db:
            return [state for state, in db.execute("SELECT state FROM events ORDER BY rowid")]

    def attempt(self, loader=None, runner=stub):
        return execute(self.path, self.plan, self.manifest, TODAY, loader or self.parts.__getitem__, runner)

    def test_as_of_does_not_count_partial_or_prefreeze_month(self):
        b = boundary(date(2026, 12, 28), date(2026, 12, 28))
        self.assertEqual(b["elapsed_full_months"], 0)
        self.assertEqual(b["earliest_theoretical_end"], "2028-12")
        self.assertEqual(boundary(date(2028, 12, 30), date(2026, 12, 28))["elapsed_full_months"], 23)

    def test_no_read_or_claim_when_metadata_rejected(self):
        for field, value in [("mode", "REAL"), ("rc1", "wrong"), ("executor", "changed"),
                             ("approved_on", "2050-01-02"), ("market", "crypto"),
                             ("warmup", self.plan["warmup"][:-1]),
                             ("sessions", self.plan["sessions"][1:])]:
            modified = dict(self.plan, **{field: value})
            with self.subTest(field=field), self.assertRaises(ValueError):
                execute(self.path, modified, dict(self.manifest, plan=fingerprint(modified)), TODAY,
                        lambda _: self.fail("read before admission"), stub)
        with self.assertRaisesRegex(ValueError, "unfinished"):
            screen(self.plan, self.manifest, date(2051, 12, 31))
        self.assertEqual(self.events(), [])

    def test_previous_window_and_duplicate_payload(self):
        old, manifest, _ = fixture("2025-01")
        with self.assertRaisesRegex(ValueError, "overlap"):
            screen(old, manifest, TODAY)
        alias = deepcopy(self.manifest)
        alias["sha256"]["bars"] = alias["sha256"]["shares"]
        with self.assertRaisesRegex(ValueError, "aliased"):
            screen(self.plan, alias, TODAY)

    def test_mismatched_custodian_manifest_and_missing_registry(self):
        wrong = deepcopy(self.manifest)
        wrong["sha256"]["bars"] = "b" * 64
        with self.assertRaisesRegex(ValueError, "approval"):
            execute(self.path, self.plan, wrong, TODAY, lambda _: self.fail(), stub)
        self.assertEqual(self.events(), [])
        with self.assertRaises(FileExistsError):
            provision(self.path, self.plan, self.manifest)
        with self.assertRaises(FileNotFoundError):
            execute(self.path.with_name("missing.db"), self.plan, self.manifest, TODAY, lambda _: self.fail(), stub)

    def test_claim_committed_before_read_and_failure_consumes(self):
        def broken(_):
            self.assertEqual(self.events(), ["claimed"])
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.attempt(broken)
        self.assertEqual(self.events(), ["claimed", "failed"])
        with self.assertRaisesRegex(ValueError, "consumed"):
            self.attempt()

    def test_hard_stop_after_claim_blocks_restart(self):
        from ts3.p5_custody import event
        with closing(database(self.path)) as db:
            with db:
                event(db, "claimed", {})
        with self.assertRaisesRegex(ValueError, "consumed"):
            self.attempt(lambda _: self.fail("opened after interrupted attempt"))
        self.assertEqual(self.events(), ["claimed"])

    def test_queue_rejects_changed_before_first_read(self):
        with self.assertRaisesRegex(ValueError, "input changed"):
            self.attempt(lambda _: b"unexpected")
        self.assertEqual(self.events(), ["claimed", "failed"])

    def test_post_read_drift_burns_attempt(self):
        seen = set()
        def loader(key):
            if key in seen:
                return b"changed"
            seen.add(key)
            return self.parts[key]
        with self.assertRaisesRegex(ValueError, "post-read"):
            self.attempt(loader)
        self.assertEqual(self.events(), ["claimed", "failed"])

    def test_concurrent_requests_one_winner(self):
        def call(_):
            try:
                self.attempt()
                return "done"
            except ValueError as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(call, range(2)), ["done", "attempt already consumed"])
        self.assertEqual(self.events(), ["claimed", "completed"])

    def test_end_to_end_and_read_only_receipt(self):
        result = self.attempt(runner=evaluate)
        self.assertEqual(result["mode"], DEMO)
        self.assertFalse(result["deployable"] or result["holdout_allowed"])
        self.assertEqual(result["signal_months"], 24)
        for scenario in ("base", "double"):
            counts = result["checks"][scenario]
            self.assertEqual(counts["days"], len(self.plan["sessions"]))
            self.assertGreater(counts["fills"], 0)
        self.assertNotEqual(result["checks"]["base"]["sha256"]["daily"],
                            result["checks"]["double"]["sha256"]["daily"])
        verify_receipt(self.path, self.plan, self.manifest, result)
        with self.assertRaises(ValueError):
            verify_receipt(self.path, self.plan, self.manifest, dict(result, signal_months=23))
        with self.assertRaisesRegex(ValueError, "consumed"):
            self.attempt()
        self.assertEqual(self.events(), ["claimed", "completed"])

    def test_missing_quote_day_and_future_annual(self):
        dates = calendar(self.plan["warmup"] + self.plan["sessions"])
        data = dict(self.parts)
        bars = pd.read_parquet(io.BytesIO(data["bars"]))
        data["bars"] = bars[bars.date != dates[100]].to_parquet(index=False)
        with self.assertRaisesRegex(ValueError, "calendar gap"):
            dataset(data, dates)
        annual = pd.read_parquet(io.BytesIO(data["annual"]))
        annual.loc[0, "available_date"] = annual.report_date.iloc[0]
        with self.assertRaisesRegex(ValueError, "annual embargo"):
            dataset(dict(self.parts, annual=annual.to_parquet(index=False)), dates)

    def test_adapter_matches_frozen_code_on_synthetic_calendar(self):
        # 仅为适配旧读取器的年份限制，使用 2022 年标签的合成数据，不读取真实研究归档。
        plan, _, data = fixture("2022-01")
        dates = calendar(plan["warmup"] + plan["sessions"])
        sample = dataset(data, dates)
        days = calendar(plan["warmup"])[-1:].append(calendar(plan["sessions"])[::50])
        with TemporaryDirectory() as tmp:
            sample.paths = SimpleNamespace(daily_dir=Path(tmp))
            bars = sample.panel.reset_index().rename(columns={"code": "stock_code"})
            bars["volume"] = 10000
            bars.to_parquet(Path(tmp) / "daily-complete.parquet", index=False)
            _, frozen = score_months(sample, days)
            _, adapted = score_delivery(sample, days)
        pd.testing.assert_frame_equal(frozen, adapted, check_exact=True)
