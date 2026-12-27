from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from custody import archive as vault
from ts3.p5 import LOCK
from ts3.p5_custody import PARTS


def as_of(day):
    return datetime.fromisoformat(day).replace(tzinfo=timezone.utc)


class Custody(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for directory in ("state", "approval", "inbox", "health"):
            (self.root / directory).mkdir()
        vault.initialize(self.root)
        self.plan = dict(version="A01-RC1", lock=LOCK, market="ashare", source="synthetic",
                         approved_on="2027-01-15", warmup="2027-02", first="2027-06", months=24)

    def put(self, name, body):
        (self.root / "approval" / (name + ".json")).write_text(json.dumps(body), encoding="utf8")

    def review(self, day, seen="2026-11-30", isolated=True):
        self.put("review", dict(plan=vault.digest(self.plan), reviewed_on=day,
                                last_seen=seen, isolated=isolated))

    def stage(self):
        self.put("plan", self.plan)
        self.review("2027-01-15")
        self.assertEqual(vault.tick(self.root, as_of("2027-01-16"))["state"], "WAITING_MONTH")
        self.review("2027-03-01")

    def deliver(self, period="2027-02"):
        folder = self.root / "inbox" / period
        folder.mkdir()
        hashes = {}
        for part in PARTS:
            data = ("synthetic-" + period + "-" + part).encode()
            (folder / (part + ".parquet")).write_bytes(data)
            hashes[part] = hashlib.sha256(data).hexdigest()
        self.put(period, dict(plan=vault.digest(self.plan), period=period, sha256=hashes))
        return folder

    def count(self, table):
        with closing(vault.open_db(self.root)) as db:
            return db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]

    def test_frozen_lineage_and_no_approval(self):
        self.assertEqual(LOCK, vault.LOCK)
        self.assertEqual(PARTS, vault.PARTS)
        with patch.object(vault, "ingest", side_effect=AssertionError):
            self.assertEqual(vault.tick(self.root, as_of("2027-03-01"))["state"], "WAITING_PLAN")
        with self.assertRaises(vault.Rejected):
            vault.initialize(self.root)

    def test_no_early_read_and_stale_review(self):
        self.stage()
        self.deliver()
        self.review("2027-02-28")
        with patch.object(vault, "ingest", side_effect=AssertionError):
            self.assertEqual(vault.tick(self.root, as_of("2027-02-28"))["due"], 0)
            self.assertEqual(vault.tick(self.root, as_of("2027-03-01"))["state"], "REVIEW_REQUIRED")
        self.assertEqual(self.count("months"), 0)

    def test_missing_month_stops_later_ingest(self):
        self.stage()
        self.review("2027-04-01")
        self.deliver("2027-03")
        status = vault.tick(self.root, as_of("2027-04-01"))
        self.assertEqual((status["state"], status["due"], status["sealed"]), ("MISSING", 2, 0))
        self.deliver()
        self.assertEqual(vault.tick(self.root, as_of("2027-04-01"))["sealed"], 2)

    def test_concurrent_ticks_and_read_only_history(self):
        self.stage()
        self.deliver()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: vault.tick(self.root, as_of("2027-03-01")), range(2)))
        self.assertEqual([r["state"] for r in results], ["ARCHIVED", "ARCHIVED"])
        self.assertEqual(self.count("blocks"), 7)
        self.assertEqual(self.count("months"), 1)
        with closing(vault.open_db(self.root)) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM history")

    def test_tamper_rolls_back_and_latches(self):
        self.stage()
        folder = self.deliver()
        path = folder / "dividends.parquet"
        initial = path.read_bytes()
        path.write_bytes(b"edited")
        self.assertEqual(vault.tick(self.root, as_of("2027-03-01"))["state"], "QUARANTINED")
        self.assertEqual(self.count("blocks"), 0)
        path.write_bytes(initial)
        self.assertEqual(vault.tick(self.root, as_of("2027-03-02"))["state"], "QUARANTINED")

    def test_relabelled_bars_rejected_even_with_new_ticket(self):
        self.stage()
        first = self.deliver()
        vault.tick(self.root, as_of("2027-03-01"))
        second = self.deliver("2027-03")
        self.review("2027-04-01")
        ticket = vault.metadata(self.root / "approval/2027-03.json")
        data = (first / "bars.parquet").read_bytes()
        (second / "bars.parquet").write_bytes(data)
        ticket["sha256"]["bars"] = hashlib.sha256(data).hexdigest()
        self.put("2027-03", ticket)
        result = vault.tick(self.root, as_of("2027-04-01"))
        self.assertEqual((result["state"], result["sealed"]), ("QUARANTINED", 1))

    def test_standalone_worker_under_isolated_python(self):
        import subprocess
        import sys
        program = Path(vault.__file__).resolve()
        result = subprocess.run([sys.executable, "-I", "-S", "-B", str(program), "status"],
                                text=True, capture_output=True)
        self.assertEqual((result.returncode, result.stdout.strip()), (3, "FAULT"))

    def test_unapproved_hard_link(self):
        self.stage()
        folder = self.deliver()
        os.link(folder / "bars.parquet", self.root / "alias")
        self.assertEqual(vault.tick(self.root, as_of("2027-03-01"))["state"], "QUARANTINED")

    def test_interruption_resumes_without_partial_delivery(self):
        self.stage()
        self.deliver()
        with patch.object(vault, "verify_month", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                vault.tick(self.root, as_of("2027-03-01"))
        self.assertEqual(self.count("blocks"), 0)
        self.assertEqual(vault.tick(self.root, as_of("2027-03-02"))["sealed"], 1)

    def test_exposure_or_withdrawal_is_terminal(self):
        self.stage()
        self.deliver()
        self.assertEqual(vault.tick(self.root, as_of("2027-03-01"))["sealed"], 1)
        self.review("2027-03-02", seen="2027-02-01")
        self.assertEqual(vault.tick(self.root, as_of("2027-03-02"))["state"], "QUARANTINED")
        self.assertEqual(self.count("months"), 1)

    def test_reject_retroactive_plan_and_rule_changes(self):
        self.put("plan", self.plan)
        self.assertEqual(vault.tick(self.root, as_of("2027-03-01"))["state"], "QUARANTINED")
        for key, value in [("lock", "new"), ("months", 23), ("warmup", "2026-10")]:
            with self.assertRaises(vault.Rejected):
                vault.schedule(dict(self.plan, **{key: value}), as_of("2027-03-01").date())

    def test_inbox_no_longer_needed_but_ticket_must_match(self):
        self.stage()
        folder = self.deliver()
        vault.tick(self.root, as_of("2027-03-01"))
        folder.rename(self.root / "closed")
        self.assertEqual(vault.tick(self.root, as_of("2027-03-02"))["state"], "ARCHIVED")
        self.put("2027-02", {})
        self.assertEqual(vault.tick(self.root, as_of("2027-03-03"))["state"], "QUARANTINED")

    def test_full_term_only_pending_review(self):
        self.stage()
        for offset in range(28):
            self.deliver(vault.month("2027-02", offset))
        self.review("2029-06-01")
        doc = vault.tick(self.root, as_of("2029-06-01"))
        self.assertEqual((doc["state"], doc["sealed"]), ("SEALED_PENDING_REVIEW", 28))
        self.assertEqual(doc["validation"], "LOCKED")
        self.assertFalse(doc["deployable"])

    def test_heartbeat_stale_or_invalid(self):
        self.stage()
        now = as_of("2027-03-01")
        doc = vault.tick(self.root, now)
        vault.publish(self.root / "health", doc)
        saved = vault.metadata(self.root / "health/health.json")
        self.assertEqual(set(saved), vault.PUBLIC_KEYS)
        self.assertEqual(vault.health(saved, now + timedelta(hours=37)), "STALE")
        self.assertEqual(vault.health(saved, now - timedelta(seconds=1)), "STALE")
        with self.assertRaises(vault.Rejected):
            vault.health(dict(saved, prices=[]), now)

    def test_missing_db_never_reinitialized(self):
        path = self.root / "state/archive.sqlite3"
        path.rename(self.root / "saved.db")
        self.assertEqual(vault.tick(self.root, as_of("2027-01-01"))["state"], "FAULT")
        self.assertFalse(path.exists())
