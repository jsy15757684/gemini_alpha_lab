#!/usr/bin/env python3
"""매매 일지 · 종목별 요약에서 예전 빗썸(암호화폐) 체결을 빼는지 본다 (v6 부터 미국 ETF 전용)."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from services import trader   # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✅' if ok else '❌'} {len(PASS) + len(FAIL):2d}. {name}  — {detail}")


rows = [
    {"coin": "XRP", "coinName": "리플", "currency": "KRW", "action": "SELL", "time": "2026-10-01 10:00:00",
     "amountKrw": 100000, "pnlKrw": 5000},
    {"coin": "SOL", "coinName": "솔라나", "broker": "bithumb", "currency": "KRW", "action": "BUY",
     "time": "2026-10-02 10:00:00", "amountKrw": 50000, "pnlKrw": 0},
    {"coin": "TQQQ", "broker": "namuh", "currency": "USD", "action": "SELL", "time": "2026-12-01 14:48:42",
     "amountKrw": 775.5, "pnlKrw": 71.03},
]
h = trader.bot_manager.all_trade_history(rows=rows)
s = h["summary"]
coins = [c["coin"] for c in s["byCoin"]]
check("종목별 요약에 암호화폐가 없다", coins == ["TQQQ"], f"{coins}")
check("체결 일지에 암호화폐 행이 없다", [t["coin"] for t in h["trades"]] == ["TQQQ"], f"{[t['coin'] for t in h['trades']]}")
check("합계 매매 횟수 · 암호화폐 집계도 0", s["totalTrades"] == 1 and s["crypto"]["totalTrades"] == 0, f"{s['totalTrades']}")

print()
print(f"통과 {len(PASS)} · 실패 {len(FAIL)}")
sys.exit(1 if FAIL else 0)
