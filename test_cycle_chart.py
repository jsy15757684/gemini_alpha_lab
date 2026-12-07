#!/usr/bin/env python3
"""사이클 차트 데이터 — 그 사이클의 체결 · 평단 변화 · 익절선 · 일봉."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from services import muma_sheet as m   # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✅' if ok else '❌'} {len(PASS) + len(FAIL):2d}. {name}  — {detail}")


def T(t, act, u, p, pnl=0.0, bot="B"):
    return {"botId": bot, "coin": "TQQQ", "currency": "USD", "broker": "namuh", "time": t, "action": act,
            "units": u, "price": p, "pnlKrw": pnl}


trades = [T("2026-11-16 21:05:00", "BUY_CHUNK", 2, 50.0), T("2026-11-17 21:05:00", "BUY_CHUNK", 2, 46.0),
          T("2026-11-20 15:10:00", "SELL", 4, 53.0, 20.0),
          T("2026-12-01 21:05:00", "BUY_CHUNK", 2, 49.39), T("2026-12-02 21:05:00", "BUY_CHUNK", 4, 52.84),
          T("2026-12-03 21:05:00", "SELL_QUARTER", 1, 51.0, -0.7),
          T("2026-12-01 21:05:00", "BUY_CHUNK", 3, 38.2, bot="OTHER")]
prices = [{"date": f"2026-11-{d:02d}", "close": 50.0} for d in range(1, 31)] + \
         [{"date": f"2026-12-{d:02d}", "close": 49.0} for d in range(1, 5)]

print("── 끝난 사이클 ──")
c = m.cycle_chart(trades, "B", "2026-11-16", prices, tp_pct=10.0)
check("첫 매수부터 전량 매도까지만", [e["action"] for e in c["events"]] == ["BUY_CHUNK", "BUY_CHUNK", "SELL"] and not c["open"]
      and c["end"] == "2026-11-20", f"{[e['action'] for e in c['events']]}")
check("평단은 매수마다 가중평균 (50 → 48)", [a["avg"] for a in c["avg"]] == [50.0, 48.0], f"{c['avg']}")
check("앞뒤 7일 시세를 함께 준다", c["prices"][0]["date"] == "2026-11-09" and c["prices"][-1]["date"] == "2026-11-27", "")
check("매도 손익이 실린다", c["events"][-1]["pnl"] == 20.0 and c["events"][-1]["side"] == "sell", "")

print("── 진행 중 사이클 ──")
bot = {"entryPrice": 51.69, "currentPrice": 47.72}
c = m.cycle_chart(trades, "B", "2026-12-01", prices, bot=bot, tp_pct=10.0)
check("다른 봇 체결은 섞지 않는다", all(e["units"] != 3 for e in c["events"]) and c["open"], "")
check("쿼터 매도는 평단을 바꾸지 않는다", c["events"][-1]["avgAfter"] == c["events"][-2]["avgAfter"], f"{c['events']}")
check("마지막 평단은 봇 장부 값", c["avg"][-1]["avg"] == 51.69, f"{c['avg']}")
check("시세는 오늘까지 · 현재가", c["prices"][-1]["date"] == "2026-12-04" and c["currentPrice"] == 47.72 and c["tpPct"] == 10.0, "")
try:
    m.cycle_chart(trades, "B", "2027-01-01", prices); ok = False
except ValueError:
    ok = True
check("없는 사이클은 오류", ok, "")

print("── 같은 날 끝나고 시작한 사이클 ──")
tr2 = [T("2026-11-30 21:05:00", "BUY_CHUNK", 1, 40.0), T("2026-12-01 14:40:00", "SELL", 1, 44.0, 4.0),
       T("2026-12-01 21:05:00", "BUY_CHUNK", 3, 38.0), T("2026-12-03 15:00:00", "SELL", 3, 42.0, 12.0)]
c = m.cycle_chart(tr2, "B", "2026-12-01", prices)
check("전량 매도한 날 시작한 새 사이클은 그 뒤 매수부터", [e["action"] for e in c["events"]] == ["BUY_CHUNK", "SELL"]
      and c["events"][0]["price"] == 38.0 and c["avg"][-1]["avg"] == 38.0, f"{c['events']}")
c = m.cycle_chart(tr2, "B", "2026-11-30", prices)
check("앞 사이클은 그날 매도까지", [e["action"] for e in c["events"]] == ["BUY_CHUNK", "SELL"] and c["end"] == "2026-12-01", "")

print("── 화면 연결 ──")
here = os.path.dirname(os.path.abspath(__file__))
js = open(os.path.join(here, "static/js/app.js"), encoding="utf-8").read()
srv = open(os.path.join(here, "server.py"), encoding="utf-8").read()
check("API · 차트 · 사이클 표 클릭", '@app.get("/api/muma/cycle_chart")' in srv and "/api/muma/cycle_chart" in js
      and "renderCycleChart" in js and "tr[data-cycle]" in js, "")

print("── 거래 달력 ──")
import server   # noqa: E402
from fastapi import HTTPException   # noqa: E402
r = server.us_market_calendar(2026)
check("미국장 휴장 · 조기 마감 달력 (12/25 휴장 · 12/24 · 11/27 13시 마감)",
      "2026-12-25" in r["holidays"] and "2026-12-24" in r["halfDays"] and "2026-11-27" in r["halfDays"], "")
try:
    server.us_market_calendar(1800); ok = False
except HTTPException as e:
    ok = e.status_code == 400
check("이상한 연도는 거부", ok, "")
check("화면: 달력 · 미국 날짜 변환 · 날짜 누르면 체결 표",
      all(x in js for x in ("renderCalendar", 'timeZone: "America/New_York"', "renderCalDetail", "/api/calendar/us_market")), "")

print()
print(f"통과 {len(PASS)} · 실패 {len(FAIL)}")
sys.exit(1 if FAIL else 0)
