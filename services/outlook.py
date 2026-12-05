"""40회 소진 미리 보기 — 봇마다 남은 회차, 지금 속도로 소진(쿼터 대응)까지 남은 날, 손실률 표시.

무한매수는 매수가 체결된 날만 회차가 오른다. 종가가 LOC 상한보다 높게 끝나면 그날은 안 산다.
그래서 '빠르면'(남은 장마다 산다)과 '지금 속도면'(이번 사이클에서 장 열린 날 대비 산 날의 비율)을
같이 보여 준다. 날짜는 NYSE 휴장일 · 주말을 건너뛴 거래일로 센다.
"""

import math
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, Optional

from services.market_schedule import get_nyse_holidays

WARN_PCT = -15.0     # 평단 대비 이만큼 빠지면 주의
DANGER_PCT = -20.0   # 이만큼이면 경고 (엑셀 '스플릿법' 기준과 같다)
MIN_PACE_DAYS = 3    # 사이클이 이보다 짧으면 속도를 내지 않는다 (하루 이틀로는 의미가 없다)
BUY_ACTIONS = ("BUY", "BUY_CHUNK")
_HOLIDAYS: Dict[int, set] = {}


def _is_trading_day(d: date) -> bool:
    if d.weekday() >= 5:
        return False
    if d.year not in _HOLIDAYS:
        _HOLIDAYS[d.year] = set(get_nyse_holidays(d.year))
    return d not in _HOLIDAYS[d.year]


def trading_days_between(start: date, end: date) -> int:
    """start ~ end (양끝 포함) 거래일 수."""
    n, d = 0, start
    while d <= end:
        n += _is_trading_day(d)
        d += timedelta(days=1)
    return n


def add_trading_days(start: date, n: int) -> date:
    """start 다음 거래일부터 n 번째 거래일."""
    d = start
    while n > 0:
        d += timedelta(days=1)
        if _is_trading_day(d):
            n -= 1
    return d


def cycle_start(trades: Iterable[Dict[str, Any]]) -> Optional[date]:
    """마지막 전량 매도(SELL) 뒤 첫 매수의 날짜. 체결 시각은 서버 시계(UTC) 문자열이다 —
    미국장 정산(21:05 UTC 무렵)은 그날 미국 날짜와 같다."""
    chrono = sorted(trades, key=lambda t: t.get("time") or "")
    last_exit = max((i for i, t in enumerate(chrono) if t.get("action") == "SELL"), default=-1)
    for t in chrono[last_exit + 1:]:
        if t.get("action") in BUY_ACTIONS:
            try:
                return datetime.strptime(str(t.get("time"))[:10], "%Y-%m-%d").date()
            except ValueError:
                return None
    return None


def outlook(turn: int, split: int, pnl_pct: Optional[float], start: Optional[date],
            today: Optional[date] = None) -> Dict[str, Any]:
    today = today or date.today()
    split = int(split or 40)
    turn = int(turn or 0)
    out: Dict[str, Any] = {"remaining": max(0, split - turn), "exhausted": turn >= split,
                           "cycleDays": None, "pace": None, "fastestDate": None, "paceDate": None,
                           "paceDays": None, "level": None}
    if pnl_pct is not None and turn > 0:
        out["level"] = "danger" if pnl_pct <= DANGER_PCT else ("warn" if pnl_pct <= WARN_PCT else None)
    if turn <= 0 or out["exhausted"]:
        return out
    out["fastestDate"] = add_trading_days(today, out["remaining"]).isoformat()
    if start:
        days = trading_days_between(start, today)
        out["cycleDays"] = days
        if days >= MIN_PACE_DAYS:
            pace = min(1.0, turn / days)
            out["pace"] = round(pace, 2)
            need = math.ceil(out["remaining"] / pace)
            out["paceDays"] = need
            out["paceDate"] = add_trading_days(today, need).isoformat()
    return out
