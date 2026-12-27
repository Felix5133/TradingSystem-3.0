"""固定合成序列。没有外部行情、真实验证库或自选时间窗口参数。"""
from datetime import date
import json
from uuid import uuid4

import numpy as np
import pandas as pd

from .catalog import BASE, fingerprint, sha
from .p5 import LOCK, check_lock
from .p5_custody import DEMO, implementation, provision, execute, verify_receipt
from .p5_engine import evaluate
from .policy import require
from .rc1 import VERSION


def fixture(start="2050-01"):
    rng = np.random.default_rng(514)
    months = pd.period_range(start, periods=24, freq="M")
    sessions = pd.bdate_range(months[0].start_time, months[-1].end_time)
    warm = pd.bdate_range(end=sessions[0]-pd.Timedelta(days=1), periods=75)
    dates = warm.append(sessions)
    n = 144
    codes = [f"SYN{i:03}" for i in range(n)]
    shape = (len(dates), n)
    close = 10 * np.exp(np.cumsum(rng.normal(0, .003, shape), axis=0))
    previous = np.vstack([close[0], close[:-1]])
    opening = previous * np.exp(rng.normal(0, .001, shape))
    index = pd.MultiIndex.from_product([dates, codes], names=["date", "code"])
    bars = pd.DataFrame(dict(open=opening.ravel(), close=close.ravel(), pre_close=previous.ravel(),
                             high=np.maximum(opening, close).ravel()*1.01, low=np.minimum(opening, close).ravel()*.99,
                             amount=3.e8, factor=1., tradable=True, st=False, delisted=False), index=index)
    shares = pd.DataFrame(dict(code=codes, shares=np.repeat([3e8, 7e8, 1.5e9, 3e9], 36),
                               end_date=warm[0], available_date=warm[1]))
    industries = pd.concat([pd.DataFrame(dict(code=codes, industry=["甲", "乙"]*(n//2), available_date=d))
                            for d in pd.date_range(warm[0], dates[-1], freq="MS")], ignore_index=True)
    annual, quarters = [], []
    for year in range(warm[0].year - 6, dates[-1].year - 1):
        common = dict(code=codes, report_date=pd.Timestamp(year, 12, 31),
                      available_date=pd.Timestamp(year+2, 5, 1), bps=3.,
                      profit=rng.uniform(.15, .8, n) * shares.shares, ocfps=.4)
        annual.append(pd.DataFrame(dict(**common, roe=.12, eps=.36)))
        for q in range(1, 5):
            end = pd.Period(f"{year}Q{q}", freq="Q").end_time.normalize()
            report = dict(common, report_date=end, available_date=end + pd.Timedelta(days=60),
                          report_shares=shares.shares, profit=common["profit"] * q / 4, ocfps=.1 * q)
            quarters.append(pd.DataFrame(report))
    tables = dict(bars=bars.reset_index(), shares=shares, industries=industries,
                  benchmark=pd.DataFrame(dict(date=dates, close=close.mean(axis=1))),
                  annual=pd.concat(annual, ignore_index=True), quarters=pd.concat(quarters, ignore_index=True),
                  dividends=pd.DataFrame(dict(code=codes, ex_date=sessions[70], div_per_share=.1)))
    plan = dict(mode=DEMO, version=VERSION, market="ashare", rc1=LOCK, executor=implementation(),
                source="fixture-v1", approved_on=str(warm[0].date()), start_month=start,
                warmup=list(warm.strftime("%Y-%m-%d")), sessions=list(sessions.strftime("%Y-%m-%d")))
    payload = {k: v.to_parquet(index=False) for k, v in tables.items()}
    delivery = dict(plan=fingerprint(plan), sha256={k: sha(v) for k, v in payload.items()})
    return plan, delivery, payload


def rehearse():
    check_lock()
    plan, delivery, parts = fixture()
    trial = uuid4().hex
    out = BASE / ".local" / "p5-demo" / trial
    out.mkdir(parents=True, exist_ok=False)
    path = out / "synthetic.sqlite3"
    provision(path, plan, delivery)
    result = execute(path, plan, delivery, date(2052, 1, 1), parts.__getitem__, evaluate)
    verify_receipt(path, plan, delivery, result)
    with (out / "receipt.json").open("x", encoding="utf8") as stream:
        json.dump(dict(plan=plan, delivery=delivery, result=result), stream, allow_nan=False)
    return receipt(trial)


def receipt(trial):
    require(len(trial) == 32 and all(c in "0123456789abcdef" for c in trial), "invalid demo id")
    out = BASE / ".local" / "p5-demo" / trial
    path = out / "receipt.json"
    require(path.resolve(strict=True) == path, "redirected receipt")
    saved = json.loads(path.read_bytes())
    result = saved["result"]
    verify_receipt(out / "synthetic.sqlite3", saved["plan"], saved["delivery"], result)
    counts = {k: {"fills": v["fills"], "days": v["days"]} for k, v in result["checks"].items()}
    return dict(mode=DEMO, trial=trial, checks=counts, signal_months=result["signal_months"],
                receipt_verified=True, real_attempt_spent=False, holdout_allowed=False, deployable=False)
