#!/usr/bin/env python3
"""40회 소진 미리 보기 — 남은 회차 · 빠르면/지금 속도면 소진일 · 평단 대비 손실 표시."""

import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))

from services import outlook as o   # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✅' if ok else '❌'} {len(PASS) + len(FAIL):2d}. {name}  — {detail}")


print("── 거래일 ──")
check("주말 · 추수감사절(2026-11-26)을 건너뛴다",
      o.trading_days_between(date(2026, 11, 23), date(2026, 11, 29)) == 4, f"{o.trading_days_between(date(2026, 11, 23), date(2026, 11, 29))}")
check("금요일 다음 1거래일은 월요일", o.add_trading_days(date(2026, 12, 4), 1) == date(2026, 12, 7), "")
check("크리스마스(12/25 금)를 건너뛴다", o.add_trading_days(date(2026, 12, 24), 1) == date(2026, 12, 28), "")

print("── 사이클 시작 ──")
tr = [{"action": "BUY_CHUNK", "time": "2026-11-16 21:05:00"}, {"action": "SELL", "time": "2026-12-01 14:48:42"},
      {"action": "BUY_CHUNK", "time": "2026-12-01 21:05:03"}, {"action": "SELL_QUARTER", "time": "2026-12-02 21:05:00"},
      {"action": "BUY_CHUNK", "time": "2026-12-02 21:05:19"}]
check("마지막 전량 매도 뒤 첫 매수 날짜 (쿼터 매도는 사이클을 끝내지 않는다)", o.cycle_start(tr) == date(2026, 12, 1), f"{o.cycle_start(tr)}")
check("매수가 없으면 None", o.cycle_start([{"action": "SELL", "time": "2026-12-01 10:00:00"}]) is None, "")

print("── 미리 보기 ──")
r = o.outlook(10, 40, -3.0, date(2026, 11, 16), today=date(2026, 12, 4))
check("남은 30회 · 빠르면 30거래일 뒤", r["remaining"] == 30 and r["fastestDate"] == o.add_trading_days(date(2026, 12, 4), 30).isoformat(), f"{r}")
check("이번 사이클 14거래일 중 10회 체결 → 속도 0.71 · 42거래일 뒤", r["cycleDays"] == 14 and r["pace"] == 0.71 and r["paceDays"] == 42, f"{r}")
r = o.outlook(2, 40, -1.0, date(2026, 12, 3), today=date(2026, 12, 4))
check("사이클이 3거래일보다 짧으면 속도를 내지 않는다", r["pace"] is None and r["paceDate"] is None and r["fastestDate"], f"{r}")
check("-15% 이하 주의 · -20% 이하 경고", o.outlook(20, 40, -16.0, None)["level"] == "warn"
      and o.outlook(20, 40, -20.0, None)["level"] == "danger" and o.outlook(20, 40, -14.9, None)["level"] is None, "")
r = o.outlook(40, 40, -25.0, date(2026, 10, 1), today=date(2026, 12, 4))
check("40회를 다 쓰면 소진 · 날짜 없음", r["exhausted"] and r["remaining"] == 0 and r["fastestDate"] is None and r["level"] == "danger", f"{r}")
r = o.outlook(0, 40, None, None)
check("보유가 없으면 아무 표시도 없다", not r["exhausted"] and r["fastestDate"] is None and r["level"] is None, f"{r}")

print("── 아침 보고 ──")
import daily_report as dr   # noqa: E402
data = {"now": "2026-12-05T09:35:00+09:00", "services": {"bithumb-namuh": "active"}, "errors": [], "tokenHours": 20.0,
        "problems": [], "trades": {"trades": []},
        "account": {"mock": False, "holdings": [{"symbol": "TQQQ", "quantity": 4.0}]},
        "bots": {"bots": [{"botId": "T", "coin": "TQQQ", "broker": "namuh", "units": 4.0, "turn": 3, "isRunning": True,
                           "params": {"splitCount": 40}, "unrealizedPnlPct": -21.0,
                           "outlook": {"remaining": 37, "exhausted": False, "fastestDate": "2027-01-29",
                                       "paceDate": "2027-03-10", "level": "danger"}}]}}
r = dr.build(data)
check("남은 회차 · 소진 예상일을 적는다", "남은 37회 · 빠르면 01-29 · 지금 속도면 03-10" in r, "")
check("-20% 이하면 첫 줄 경보", "TQQQ 평단 대비 -20% 이하" in r.splitlines()[0], r.splitlines()[0])

print()
print(f"통과 {len(PASS)} · 실패 {len(FAIL)}")
sys.exit(1 if FAIL else 0)
