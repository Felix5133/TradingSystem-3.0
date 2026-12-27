"""只允许 P0 快照中可定位、可验证的研究数据。"""
import calendar
import csv
import hashlib
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .policy import Window, require

BASE = Path(__file__).resolve().parents[1]
SOURCES = ("original", "1.0", "2.0")
PINS = {
    "docs/HOLDOUT.md": "c219c849015ae556ace8ff03250d1838196686d343abfed8ac40937e93e85863",
    "data/ashare/index/manifest.json": "06761f6fc357cffd526e7fbef3e4561ec5b82941f02d713fede9b278e2d609ba",
    "data/ashare/daily/manifest.json": "a055102d3fbe449342f9b5aa11dbc7bf077f02b6ec6b49b2ebb7a1ca0f3b87fa",
    "data/ashare/extension/manifest.json": "629f28899508e267607392a6aeffd76822772b391c6d9fa786edd3aa1200dae4",
}
CONSUMPTION = "paper_desk/holdout/holdout_consumption_ledger.json"
RUNS = "19bc991d9a78a90fe03eae1b359d2fd766f5d63b6e41300e8401d4516036cb56"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(obj):
    return sha(json.dumps(obj, sort_keys=True, allow_nan=False, separators=(",", ":")).encode())


def checked(root, name, expected):
    path = root / name
    require(path.resolve(strict=True) == path, "redirected input")
    data = path.read_bytes()
    require(sha(data) == expected, "input changed: " + path.name)
    return data


def provenance(roots):
    raw = (BASE / "evidence/runs.csv").read_bytes().replace(b"\r\n", b"\n")
    require(sha(raw) == RUNS, "P0 inventory changed")
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf8"))))
    for source, root in zip(SOURCES, roots, strict=True):
        actual = {p.name for p in (root / "experiments").iterdir() if p.is_dir()}
        require(actual == {r["run"] for r in rows if r["source"] == source}, "review new runs")
    for row in rows:
        root = roots[SOURCES.index(row["source"])]
        folder = Path("experiments") / row["run"]
        cfg = "request.json" if row["source"] == "original" else "protocol.json"
        protocol = checked(root, folder / cfg, row["protocol_sha256"])
        markers = {m for m in ("complete.json", "failed.json") if (root / folder / m).exists()}
        marker = "failed.json" if row["status"] == "failed" else "complete.json"
        require(markers == ({marker} if row["marker_sha256"] else set()), "terminal state changed")
        if markers:
            body = checked(root, folder / marker, row["marker_sha256"])
        if row["run"].startswith("42719207"):
            hourly = json.loads(checked(root, folder / "snapshots.json", json.loads(body)["snapshots.json"]))
        if row["run"].startswith("0d107459"):
            original = json.loads(protocol)
        if row["run"].startswith("94683038"):
            replay = json.loads(protocol)
    [record] = json.loads(checked(roots[2], CONSUMPTION,
                                "c837aa8bd92373dc76f2b5f956ed3fe1796efffb38fc9c6c56f26f12c981ab9d"))
    require(original["id"] == record["experiment_id"] and not original["allow_replay_audit"]
            and replay["allow_replay_audit"], "invalid consumption history")
    for field in ("config_lock_sha256", "data_manifest_sha256", "window_key"):
        require(record[field] == original[field] == replay[field], "replay differs")
    for name, expected in PINS.items():
        checked(roots[0], name, expected)
    return rows, record, hourly


def files(roots, hourly):
    for year in range(2018, 2027):
        part = "daily" if year < 2026 else "extension"
        directory = f"data/ashare/{part}"
        name = directory + "/manifest.json"
        manifest = json.loads(checked(roots[0], name, PINS[name]))
        checksum = (manifest["years"][str(year)] if year < 2026
                    else manifest["files"]["2026.parquet"])
        end = f"{year}-12-31" if year < 2026 else "2026-09-30"
        yield f"{directory}/{year}.parquet", checksum, Window("ashare", "*", f"{year}-01-01", end)
    for symbol in ("BTCUSDT", "ETHUSDT"):
        for offset in range(16):
            year, month = 2024 + offset // 12, offset % 12 + 1
            prefix = f"{year}-{month:02d}"
            end = f"{prefix}-{calendar.monthrange(year, month)[1]}"
            yield (f"data/processed/{symbol}-1h-{prefix}.parquet", hourly[f"{symbol}-{prefix}"],
                   Window("crypto", symbol, prefix + "-01", end))


def calendar_grid(data, w):
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    field = "date" if w.market == "ashare" else "open_time"
    stamps = pq.read_table(io.BytesIO(data), columns=[field])[field]
    require(not stamps.null_count and len(stamps) > 0, "missing time")
    if w.market == "crypto":
        start = datetime.fromisoformat(w.start).replace(tzinfo=timezone.utc)
        end = datetime.fromisoformat(w.end).replace(tzinfo=timezone.utc) + timedelta(days=1)
        require(len(stamps) == (end - start) // timedelta(hours=1)
                and all(t == start + timedelta(hours=i) for i, t in enumerate(stamps.to_pylist())),
                "broken hourly grid")
        return [stamp.date().isoformat() for stamp in stamps.to_pylist()[::24]]
    sessions = sorted(d.date().isoformat() for d in pc.unique(stamps).to_pylist())
    require(w.start <= sessions[0] <= sessions[-1] <= w.end, "out-of-range session")
    return sessions


def snapshot(roots):
    runs, record, hourly = provenance(roots)
    inputs = []
    for name, checksum, window in files(roots, hourly):
        payload = checked(roots[0], name, checksum)
        days = calendar_grid(payload, window)
        inputs.append(dict(path=name, revision=checksum, window=vars(window), days=days,
                           calendar="CN_SESSION" if window.market == "ashare" else "UTC_1H",
                           available="15:00+08:00" if window.market == "ashare" else "open+1h"))
    verify_sessions(roots, runs, inputs)
    for item in inputs:
        checked(roots[0], item["path"], item["revision"])
    require(provenance(roots) == (runs, record, hourly), "source history changed during audit")
    return dict(runs=runs, consumption=record, inputs=inputs)


def verify_sessions(roots, runs, inputs):
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    dates = [d for source in inputs if source["calendar"] == "CN_SESSION"
             for d in source["days"] if d >= "2020-01-01"]
    for root, prefix in zip(roots[1:], ("8d0fce4d", "c7fca235"), strict=True):
        [row] = [r for r in runs if r["run"].startswith(prefix)]
        folder = Path("experiments") / row["run"]
        files = json.loads(checked(root, folder / "complete.json", row["marker_sha256"]))
        payload = checked(root, folder / "daily.parquet", files["daily.parquet"])
        stamps = pq.read_table(io.BytesIO(payload), columns=["date"])["date"]
        sessions = sorted(x.date().isoformat() for x in pc.unique(stamps).to_pylist())
        require(sessions == ["2019-12-31", *dates], "calendar disagrees with " + prefix)
        checked(root, folder / "daily.parquet", files["daily.parquet"])
