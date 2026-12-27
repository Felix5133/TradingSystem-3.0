import csv
import json
import re
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from audit import digest, verify

ROOT = Path(__file__).resolve().parents[1]


def records(name):
    with (ROOT / "evidence" / name).open(encoding="utf8", newline="") as fh:
        return list(csv.DictReader(fh))


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "experiment"
        self.folder.mkdir()
        self.marker = self.folder / "complete.json"

    def test_terminal_states(self):
        self.assertEqual(verify(self.folder), ("unfinished", 0))
        (self.folder / "failed.json").write_text("{}")
        self.assertEqual(verify(self.folder), ("failed", 0))
        self.marker.write_text("{}")
        self.assertEqual(verify(self.folder), ("conflict", 0))

    def test_result_alias_and_tamper(self):
        path = self.folder / "persistent.csv"
        path.write_text("a")
        self.marker.write_text(json.dumps({"result": digest(path)}))
        self.assertEqual(verify(self.folder), ("verified", 1))
        path.write_text("b")
        self.assertEqual(verify(self.folder), ("mismatch", 0))

    def test_outside_path(self):
        path = self.folder.parent / "other"
        path.write_text("abc")
        self.marker.write_text(json.dumps({"../other": digest(path)}))
        self.assertEqual(verify(self.folder), ("invalid_path", 0))

    def test_legacy_count(self):
        path = self.folder / "report.csv"
        path.write_text("price\n1\n")
        for n, state in [(1, "report_only"), (2, "wrong_count")]:
            self.marker.write_text(json.dumps({"count": n, "sha256": digest(path)}))
            self.assertEqual(verify(self.folder)[0], state)


class SnapshotTest(unittest.TestCase):
    def test_inventory(self):
        rows = records("runs.csv")
        self.assertEqual(len({r["run"] for r in rows}), 451)
        self.assertEqual(Counter(r["status"] for r in rows),
                         dict(verified=405, report_only=4, failed=38, unfinished=4))
        self.assertEqual(sum(int(r["checked"]) for r in rows), 7442)
        ok = {r["run"][:8] for r in rows if r["status"] == "verified"}
        metrics = records("metrics.csv")
        self.assertEqual(len(metrics), 157)
        self.assertTrue(all(r["run"] in ok for r in metrics))
        self.assertEqual(len(records("references.csv")), 86)

    def test_one_consumed_window(self):
        rows = [r for r in records("metrics.csv") if r["phase"] == "consumed"]
        self.assertEqual({r["run"] for r in rows}, {"0d107459"})
        self.assertEqual(len(rows), 10)
        core = {r["strategy"].split("/")[-1]: r for r in rows if r["strategy"].startswith("MULTI/")}
        self.assertAlmostEqual(float(core["cost_1x"]["sharpe_4h"]), .731931977)
        self.assertAlmostEqual(float(core["cost_2x"]["sharpe_4h"]), .457550315)
        self.assertGreaterEqual(float(core["cost_1x"]["drawdown"]), -.10)

    def test_dependence(self):
        rows = records("correlations.csv")
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(float(r["correlation"]) > .96 for r in rows))

    def test_decisions_and_links(self):
        doc = (ROOT / "docs/DECISIONS.md").read_text(encoding="utf8")
        ids = re.findall(r"^\|([ACP]\d\d)\|", doc, re.M)
        self.assertEqual(len(ids), 25)
        self.assertEqual(len(set(ids)), 25)
        for file in [*ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md")]:
            for url in re.findall(r"\]\(([^)]+)\)", file.read_text(encoding="utf8")):
                if "://" not in url:
                    self.assertTrue((file.parent / url).exists(), url)
