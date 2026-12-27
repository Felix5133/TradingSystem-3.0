from datetime import datetime
from multiprocessing import get_context
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ts3.catalog import checked, sha
from ts3.ledger import connect, create, reserve, run_trial, select_inputs, status
from ts3.policy import HISTORY, Window, assess, check_availability, require_research

CONFIG = {"decision": "2024-03-01T00:00:00+00:00"}
JAN = Window("crypto", "BTC/USDT", "2024-01-01", "2024-01-31")
SUB = Window("crypto", "btc-usdt", "2024-01-31", "2024-01-31")
FEB = Window("crypto", "BTCUSDT", "2024-02-01", "2024-02-29")


def attempt(path, trial, ready, results):
    ready.wait(10)
    try:
        reserve(path, trial, trial, SUB if trial == "one" else JAN, CONFIG)
        results.put("won")
    except ValueError as e:
        results.put(str(e))


def interrupt(path):
    reserve(path, "interrupted", "group", JAN, CONFIG)
    os._exit(17)


class PolicyTests(unittest.TestCase):
    def test_inclusive_overlap(self):
        self.assertTrue(JAN.overlaps(SUB))
        self.assertFalse(JAN.overlaps(FEB))
        self.assertFalse(JAN.overlaps(Window("crypto", "ETHUSDT", JAN.start, JAN.end)))
        self.assertTrue(JAN.overlaps(Window("crypto", "*", JAN.start, FEB.end)))
        self.assertFalse(JAN.overlaps(Window("ashare", "*", JAN.start, FEB.end)))
        with self.assertRaises(ValueError):
            Window("crypto", "BTCUSDT", JAN.end, JAN.start)

    def test_prior_exposure_and_unknown(self):
        cases = [("crypto", "2025-04-30", "2025-05-01", "consumed"),
                 ("crypto", "2026-11-30", "2026-12-01", "consumed"),
                 ("crypto", "2026-12-31", "2026-12-31", "prior_exposure"),
                 ("ashare", "2026-11-01", "2026-11-30", "prior_exposure"),
                 ("crypto", "2027-01-01", "2027-01-31", "unreviewed")]
        for market, start, end, reason in cases:
            result = assess(Window(market, "*", start, end))
            self.assertEqual(result["reason"], reason)
            self.assertFalse(result["holdout_allowed"])

    def test_union_and_covered_shard(self):
        require_research(Window("ashare", "*", "2018-01-01", "2026-09-30"))
        with self.assertRaisesRegex(ValueError, "unreviewed"):
            require_research(Window("ashare", "*", "2018-01-01", "2026-10-01"))
        with self.assertRaisesRegex(ValueError, "consumed"):
            require_research(Window("crypto", "BTCUSDT", "2025-04-30", "2025-05-01"))

    def test_time_and_revision(self):
        event, prior, decision, future = map(datetime.fromisoformat, (
            "2023-12-31T00:00:00+08:00", "2024-01-01T08:00:00+00:00",
            "2024-01-02T15:00:00+08:00", "2024-01-02T08:00:00+00:00"))
        check_availability(event, prior, decision, disclosure=True)
        check_availability(event, decision, decision)
        for stamp in (future, decision, prior.replace(tzinfo=None)):
            with self.assertRaises(ValueError):
                check_availability(event, stamp, decision, disclosure=True)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.path = root / "test.sqlite3"
        self.input = root / "sample"
        self.input.write_bytes(b"one")
        self.items = [dict(window=vars(w), revision=sha(payload), days=[w.start, w.end], path="sample")
                      for w, payload in ((JAN, b"one"), (FEB, b"two"))]
        self.registry = dict(roots=[str(root)], history=[(s, k, vars(w)) for s, k, w in HISTORY],
                             snapshot=dict(inputs=self.items, runs=[], consumption={}))
        create(self.path, self.registry)

    def test_process_conflict(self):
        ctx = get_context("spawn")
        ready, results = ctx.Event(), ctx.Queue()
        workers = [ctx.Process(target=attempt, args=(self.path, name, ready, results))
                   for name in ("one", "two")]
        for proc in workers:
            proc.start()
        ready.set()
        for proc in workers:
            proc.join(20)
            self.assertEqual(proc.exitcode, 0)
        self.assertCountEqual([results.get(timeout=2) for _ in workers], ["won", "duplicate input"])
        counts = status(self.path)["events"]
        self.assertEqual((counts["reserved"], counts["rejected"]), (1, 1))

    def test_process_crash_retains_claim(self):
        proc = get_context("spawn").Process(target=interrupt, args=(self.path,))
        proc.start()
        proc.join(20)
        self.assertEqual(proc.exitcode, 17)
        self.assertEqual(status(self.path)["pending"], ["interrupted"])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            reserve(self.path, "retry", "other", SUB, CONFIG)

    def test_gap_and_missing_coverage(self):
        with self.assertRaises(ValueError):
            select_inputs([], JAN)
        march = dict(self.items[1], window=vars(Window("crypto", "BTCUSDT", "2024-03-01", "2024-03-31")))
        with self.assertRaisesRegex(ValueError, "gap"):
            select_inputs([self.items[0], march], Window("crypto", "BTCUSDT", JAN.start, "2024-03-01"))
        with self.assertRaises(ValueError):
            checked(self.input.parent, "sample", sha(b"new"))
        with self.assertRaises(FileNotFoundError):
            checked(self.input.parent, "missing", sha(b"new"))

    def test_alias_copy_with_different_dates(self):
        path = self.path.with_name("copies.sqlite3")
        self.items[1].update(path="renamed", revision=self.items[0]["revision"])
        create(path, self.registry)
        reserve(path, "one", "a", JAN, CONFIG)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            reserve(path, "two", "b", FEB, CONFIG)

    def test_no_reset_or_change(self):
        with self.assertRaises(FileExistsError):
            create(self.path, {})
        for query in ("UPDATE registry SET checksum='x'", "DELETE FROM events"):
            with self.assertRaises(sqlite3.IntegrityError):
                with connect(self.path, write=True) as (db, _):
                    db.execute(query)
        with self.assertRaises(FileNotFoundError):
            status(self.path.with_name("absent.sqlite3"))

    def test_reject_future_and_bad_trial(self):
        with self.assertRaises(ValueError):
            reserve(self.path, "early", "a", JAN, {"decision": "2024-01-31T23:59:59+00:00"})
        reserve(self.path, "used", "a", JAN, CONFIG)
        with self.assertRaisesRegex(ValueError, "already used"):
            reserve(self.path, "used", "b", FEB, CONFIG)

    def test_revised_content_same_scope(self):
        # 不同修订的分片即使摘要变化，也不能通过重叠检测。
        import json
        from ts3.ledger import append
        with connect(self.path, write=True) as (db, _):
            previous = dict(revisions=[sha(b"old")], scopes=[vars(SUB)])
            append(db, "reserved", "previous", previous)
        with self.assertRaisesRegex(ValueError, "overlapping"):
            reserve(self.path, "new", "b", JAN, CONFIG)
        with connect(self.path) as (db, _):
            event, = db.execute("SELECT body FROM events WHERE kind='rejected'").fetchone()
            self.assertEqual(json.loads(event)["reason"], "overlapping exposure")

    def test_configuration_lock_and_unregistered_input(self):
        with self.assertRaises(ValueError):
            reserve(self.path, "inject", "b", JAN, dict(CONFIG, path="arbitrary"))
        with self.assertRaises(ValueError):
            reserve(self.path, "unknown", "b", Window("crypto", "SOLUSDT", JAN.start, JAN.end), CONFIG)
        reserve(self.path, "locked", "b", JAN, CONFIG)
        with self.assertRaisesRegex(ValueError, "already used"):
            reserve(self.path, "locked", "other", FEB, {"decision": "2025-01-01T00:00:00+00:00"})

    def test_success_requires_committed_claim(self):
        def check_claim(data, window):
            self.assertEqual(status(self.path)["events"]["reserved"], 1)
            return self.items[0]["days"]
        with patch("ts3.ledger.provenance", return_value=([], {}, {})), patch(
                "ts3.ledger.calendar_grid", side_effect=check_claim):
            result = run_trial(self.path, "good", "a", JAN, CONFIG)
        self.assertEqual(result["files"], 1)
        self.assertEqual(status(self.path)["events"]["completed"], 1)
        with self.assertRaises(ValueError):
            reserve(self.path, "repeat", "b", SUB, CONFIG)

    def test_changed_input_retains_failure(self):
        def mutate(data, window):
            self.input.write_bytes(b"edited")
            return self.items[0]["days"]
        with patch("ts3.ledger.provenance", return_value=([], {}, {})), patch(
                "ts3.ledger.calendar_grid", side_effect=mutate):
            with self.assertRaisesRegex(ValueError, "input changed"):
                run_trial(self.path, "change", "a", JAN, CONFIG)
        self.assertEqual(status(self.path)["events"]["failed"], 1)
        with self.assertRaises(ValueError):
            reserve(self.path, "next", "b", JAN, CONFIG)
