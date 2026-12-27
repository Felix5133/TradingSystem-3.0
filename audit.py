"""Read three offline experiment archives. Emit only derived evidence to a new directory."""
import argparse
import csv
import hashlib
import json
import re
from pathlib import Path


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def table(path, rows):
    with path.open("x", encoding="utf8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def verify(folder):
    manifest = folder / "complete.json"
    failed = folder / "failed.json"
    if failed.exists():
        return ("conflict" if manifest.exists() else "failed", 0)
    if not manifest.exists():
        return "unfinished", 0
    files = read(manifest)
    if not files:
        return "empty", 0
    if set(files) == {'result'} and (folder / 'persistent.csv').is_file():
        files = {'persistent.csv': files['result']}
    legacy = set(files) == {"count", "sha256"}
    if legacy:
        with (folder / "report.csv").open(encoding="utf-8-sig", newline="") as fh:
            if sum(1 for _ in csv.DictReader(fh)) != files["count"]:
                return "wrong_count", 0
        files = {"report.csv": files["sha256"]}
    for name, value in files.items():
        path = (folder / name).resolve()
        if not path.is_relative_to(folder.resolve()) or not path.is_file():
            return "invalid_path", 0
        if digest(path) != value:
            return "mismatch", 0
    return ("report_only" if legacy else "verified", len(files))


def inventory(roots):
    for label, root in zip(["original", "1.0", "2.0"], roots, strict=True):
        for folder in sorted((root / "experiments").iterdir()):
            if not folder.is_dir():
                continue
            if not re.fullmatch("[0-9a-f]{32}", folder.name):
                raise ValueError("unexpected experiment directory")
            protocol = folder / ("request.json" if label == "original" else "protocol.json")
            cfg = read(protocol)
            family = cfg.get("track") or cfg.get("mode") or cfg.get("version")
            if not family:
                family = next((Path(s).stem for s in cfg.get("hashes", {}) if s.endswith(".md")), "legacy")
            if not re.fullmatch(r"[a-zA-Z0-9_.-]+", family):
                raise ValueError(folder.name)
            state, count = verify(folder)
            if cfg.get("id", folder.name) != folder.name:
                state = "wrong_id"
            if any(cfg.get(k) for k in ("deploy", "deployable", "holdout_promoted")):
                state = "unsafe_flag"
            marker = folder / ("failed.json" if state == "failed" else "complete.json")
            yield dict(source=label, run=folder.name, family=family, status=state,
                       checked=count, protocol_sha256=digest(protocol),
                       marker_sha256=digest(marker) if marker.exists() else "")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def metrics(roots, rows):
    import numpy as np
    import pandas as pd

    def folder(prefix):
        [run] = [r for r in rows if r["run"].startswith(prefix) and r["status"] == "verified"]
        return roots[["original", "1.0", "2.0"].index(run["source"])] / "experiments" / run["run"]

    first, replay = folder("0d107459"), folder("94683038")
    [record] = [r for r in read(roots[2] / "paper_desk/holdout/holdout_consumption_ledger.json")
                if r["window_key"] == "crypto:2025-05..2026-11"]
    require(record["experiment_id"] == first.name, "ledger id")
    for run in (first, replay):
        cfg = read(run / "protocol.json")
        for key in ("config_lock_sha256", "data_manifest_sha256", "window_key"):
            require(cfg[key] == record[key], key)
        require(cfg["allow_replay_audit"] == (run == replay), "replay status")
    for name in ("daily.parquet", "holdout_eval_summary.csv", "holdout_vs_seen_comparison.csv"):
        require(digest(first / name) == digest(replay / name), name)
    expected = pd.read_csv(first / "holdout_eval_summary.csv").set_index("strategy")
    core = {}
    for prefix in ("8d0fce4d", "c7fca235", "485a55d2", "6c17cc42", "acb30b1b", "9592d31f", "0d107459"):
        data = pd.read_parquet(folder(prefix) / "daily.parquet")
        time = "date" if "date" in data else "time"
        require(data.strategy.notna().all(), prefix)
        for strategy, ledger in data.groupby("strategy"):
            t = ledger[time]
            require(t.is_monotonic_increasing and t.is_unique, strategy)
            eq = ledger.equity.to_numpy()
            ret = ledger.returns.to_numpy()
            require(np.isfinite(eq).all() and np.isfinite(ret).all() and min(eq) > 0, strategy)
            np.testing.assert_allclose(eq[1:] / eq[:-1] - 1, ret[1:], atol=1e-10, rtol=0)
            if prefix in ("8d0fce4d", "c7fca235", "6c17cc42"):
                samples = [("history", t.dt.year.between(2020, 2025)), ("seen_2026", t.dt.year == 2026)]
            else:
                samples = [("consumed" if prefix == "0d107459" else "history", t.notna())]
            for phase, mask in samples:
                r = ret[mask]
                curve = np.cumprod(np.r_[1.0, 1.0 + r])
                net = curve[-1] - 1
                dd = min(curve / np.maximum.accumulate(curve)) - 1
                sr = ""
                if phase == "consumed":
                    require(len(r) == 3475 and r[0] == 0 and (np.diff(t) == 14400).all(), strategy)
                    sr = np.mean(r[1:]) / np.std(r[1:], ddof=1) * np.sqrt(365 * 6)
                    np.testing.assert_allclose([net, dd, sr], expected.loc[strategy, ["net_return", "max_dd", "sharpe"]],
                                               rtol=0, atol=1e-10)
                    if strategy.startswith("MULTI/"):
                        core[strategy.split("/")[-1]] = (sr, dd)
                yield dict(run=prefix, strategy=strategy, phase=phase, rows=len(r),
                           net=round(net, 9), drawdown=round(dd, 9),
                           sharpe_4h=round(sr, 9) if sr != "" else "")
    s1, dd1 = core["cost_1x"]
    s2, _ = core["cost_2x"]
    result = ("HOLDOUT_PASSED" if s1 >= .80 and s2 >= .50 and dd1 >= -.10
              else "HOLDOUT_DEGRADED" if s1 > 0 else "HOLDOUT_FAILED")
    require(record["verdict"] == result, "verdict")
    legacy = folder("6ad0af03")
    for row in pd.read_csv(legacy / "summary.csv").itertuples():
        name = f"{row.start}-{row.coins}-{row.rule}"
        eq = pd.read_parquet(legacy / (name + ".parquet")).equity.to_numpy()
        curve = np.r_[10000, eq]
        net, dd = eq[-1] / 10000 - 1, min(curve / np.maximum.accumulate(curve)) - 1
        np.testing.assert_allclose([net, dd], [row.net, row.dd], rtol=0, atol=1e-10)
        yield dict(run="6ad0af03", strategy=name, phase="history", rows=len(eq),
                   net=round(net, 9), drawdown=round(dd, 9), sharpe_4h="")
    daily = pd.read_csv(folder("c4ab1785") / "underwater_daily.csv")
    trough = daily.loc[daily.date >= "2026-01-01"].nsmallest(1, "hedged_dd").iloc[0]
    require(trough.date == "2026-06-30" and abs(trough.hedged_dd + .18309226963471514) < 1e-10,
            "IM drawdown")


def dependence(roots):
    import pandas as pd

    def series(root, prefix):
        [path] = (root / "experiments").glob(prefix + "*/daily.parquet")
        return pd.read_parquet(path).pivot(index="date", columns="strategy", values="returns")

    a = series(roots[1], "8d0fce4d")
    b = series(roots[2], "c7fca235")
    require(a.index.equals(b.index), "unaligned A-share dates")
    for left, right in [(b["combo/all4_long"], b["combo/sm_long"]),
                        (b["combo/all4_long"], a["v18_all4_long"]),
                        (b["combo/sm_long"], a["v18_sm_long"])]:
        for start, end in [("2020", "2025"), ("2026-01", "2026-09")]:
            x, y = left.loc[start:end], right.loc[start:end]
            require(not x.isna().any() and not y.isna().any(), "missing returns")
            yield dict(left=x.name, right=y.name, start=start, end=end, days=len(x),
                       correlation=round(x.corr(y), 9))


def references(roots):
    for label, root, patterns in zip(
        ("original", "1.0", "2.0"), roots,
        (("docs/*_RUN.md", "docs/CN_SELECTION.md", "RESEARCH_PROTOCOL.md",
          "scripts/crypto_persistent.py", "quant/research.py"),
         ("docs/SPEC/*.md",),
         ("docs/SPEC/*.md", "docs/RESEARCH_PROTOCOL_2_0.md", "ts2/intraday/carry.py",
          "ts2/intraday/robustness.py", "ts2/audit/holdout_eval.py")), strict=True
    ):
        for pattern in patterns:
            for path in sorted(root.glob(pattern)):
                yield dict(source=label, reference=path.relative_to(root).as_posix(), sha256=digest(path))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", type=Path, nargs=3)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if any(args.out.resolve().is_relative_to(root.resolve()) for root in args.roots):
        parser.error("output must be outside archives")
    args.out.mkdir(parents=True, exist_ok=False)
    rows = list(inventory(args.roots))
    table(args.out / "runs.csv", rows)
    if any(row["status"] not in {"verified", "report_only", "failed", "unfinished"} for row in rows):
        raise SystemExit("archive anomalies, inspect runs.csv")

    table(args.out / "metrics.csv", list(metrics(args.roots, rows)))
    table(args.out / "correlations.csv", list(dependence(args.roots)))
    table(args.out / "references.csv", list(references(args.roots)))


if __name__ == "__main__":
    main()
