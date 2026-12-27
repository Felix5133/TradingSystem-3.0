"""按市场本地自然日（含首尾）判断样本用途。"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import re


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


@dataclass(frozen=True)
class Window:
    market: str
    symbol: str
    start: str
    end: str

    def __post_init__(self):
        require(self.market in {"ashare", "crypto"}, "unknown market")
        symbol = self.symbol.upper()
        if symbol != "*":
            if self.market == "crypto":
                require(re.fullmatch(r"[A-Z0-9]{2,12}[-/]?USDT(:USDT)?", symbol), "unknown pair")
                symbol = symbol.split(":")[0].replace("-", "").replace("/", "")
            else:
                require(re.fullmatch(r"(SH|SZ)?[0-9]{6}(\.(SH|SZ))?", symbol), "unknown security")
                symbol = re.search("[0-9]{6}", symbol)[0]
        object.__setattr__(self, "symbol", symbol)
        for value in (self.start, self.end):
            require(date.fromisoformat(value).isoformat() == value, "use YYYY-MM-DD")
        require(self.start <= self.end, "reversed window")

    def overlaps(self, other):
        return (self.market == other.market
                and (self.symbol == other.symbol or "*" in (self.symbol, other.symbol))
                and self.start <= other.end and other.start <= self.end)


# 跨项目按最严格用途合并。归档覆盖只隔离，不推定实际看过每个交易日。
HISTORY = (
    ("original/index", "archived", Window("ashare", "*", "2014-12-31", "2026-11-30")),
    ("original/CN", "seen", Window("ashare", "*", "2018-01-01", "2025-12-31")),
    ("1.0/A", "seen", Window("ashare", "*", "2019-12-31", "2026-09-30")),
    ("2.0/A", "seen", Window("ashare", "*", "2019-12-31", "2026-09-30")),
    ("original/crypto", "seen", Window("crypto", "*", "2021-01-01", "2025-04-30")),
    ("2.0/crypto", "seen", Window("crypto", "*", "2024-01-01", "2025-04-30")),
    ("2.0/holdout", "consumed", Window("crypto", "*", "2025-05-01", "2026-11-30")),
    ("original/observed", "seen", Window("crypto", "*", "2026-12-01", "2026-12-31")),
)


def assess(window):
    hits = [(source, state) for source, state, old in HISTORY if old.overlaps(window)]
    return {"holdout_allowed": False, "matches": hits,
            "reason": "consumed" if any(s == "consumed" for _, s in hits)
            else "prior_exposure" if hits else "unreviewed"}


def require_research(window):
    require(assess(window)["reason"] != "consumed", "consumed window")
    cursor = date.fromisoformat(window.start)
    spans = sorted((w.start, w.end) for _, state, w in HISTORY
                   if state == "seen" and w.overlaps(window)
                   and w.symbol in ("*", window.symbol))
    for start, end in spans:
        if date.fromisoformat(start) > cursor:
            break
        cursor = max(cursor, date.fromisoformat(end) + timedelta(days=1))
    require(cursor > date.fromisoformat(window.end), "unreviewed window")


def check_availability(event, available, decision, *, disclosure=False):
    for stamp in (event, available, decision):
        require(isinstance(stamp, datetime) and stamp.utcoffset() is not None, "timezone required")
    require(event <= available <= decision, "future or unavailable field")
    if disclosure:
        shanghai = timezone(timedelta(hours=8))
        require(available.astimezone(shanghai).date() < decision.astimezone(shanghai).date(),
                "same-day disclosure")
